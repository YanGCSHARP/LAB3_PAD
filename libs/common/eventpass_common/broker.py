"""RabbitMQ: one durable topic exchange `eventpass.events` for all domain events.

Publishers send `<entity>.<event>` routing keys (user.registered, booking.confirmed, ...).
A consumer declares a durable queue named after its service and binds the keys it needs.
All replicas of one service read the same queue (competing consumers), so each event
is processed once per service, and scaling the service spreads the load.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika.abc import AbstractIncomingMessage

from .logging import request_id_var
from .settings import env, rabbitmq_params

log = logging.getLogger("broker")

Handler = Callable[[str, dict, str], Awaitable[None]]   # routing_key, payload, message_id


class Broker:
    def __init__(self) -> None:
        self.exchange_name = env("EVENTS_EXCHANGE", "eventpass.events")
        self.connection: aio_pika.abc.AbstractRobustConnection | None = None
        self.channel: aio_pika.abc.AbstractChannel | None = None
        self.exchange: aio_pika.abc.AbstractExchange | None = None

    async def connect(self) -> None:
        # connect_robust reconnects and restores queues/consumers after a RabbitMQ restart
        self.connection = await aio_pika.connect_robust(**rabbitmq_params(), timeout=5)
        self.channel = await self.connection.channel()
        await self.channel.set_qos(prefetch_count=10)
        self.exchange = await self.channel.declare_exchange(
            self.exchange_name, aio_pika.ExchangeType.TOPIC, durable=True)

    async def ping(self) -> None:
        if self.connection is None or self.connection.is_closed:
            raise RuntimeError("RabbitMQ connection is closed")

    async def publish(self, routing_key: str, payload: dict) -> bool:
        """Best effort: a lost event must not fail the business operation that already
        committed (the outbox pattern would make it reliable; see README)."""
        if self.exchange is None:
            log.error("event %s not published: broker not connected", routing_key)
            return False
        message = aio_pika.Message(
            body=json.dumps(payload, default=str, ensure_ascii=False).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=uuid.uuid4().hex,
            headers={"x-request-id": request_id_var.get()},
        )
        try:
            await self.exchange.publish(message, routing_key=routing_key)
            log.info("published %s", routing_key)
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("event %s not published: %s", routing_key, exc)
            return False

    async def consume(self, queue_name: str, binding_keys: list[str], handler: Handler) -> None:
        assert self.channel is not None and self.exchange is not None
        queue = await self.channel.declare_queue(queue_name, durable=True)
        for key in binding_keys:
            await queue.bind(self.exchange, routing_key=key)

        async def on_message(message: AbstractIncomingMessage) -> None:
            token = request_id_var.set(str((message.headers or {}).get("x-request-id", "-")))
            try:
                payload = json.loads(message.body)
                await handler(message.routing_key or "", payload, message.message_id or uuid.uuid4().hex)
                await message.ack()
            except Exception as exc:  # noqa: BLE001
                # e.g. database briefly unavailable: give it a second and put the message back
                log.error("failed to handle %s: %s", message.routing_key, exc)
                await asyncio.sleep(1)
                await message.nack(requeue=True)
            finally:
                request_id_var.reset(token)

        await queue.consume(on_message)
        log.info("consuming %s from queue %s", binding_keys, queue_name)

    async def close(self) -> None:
        if self.connection is not None:
            await self.connection.close()
