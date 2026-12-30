from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from pathlib import Path
from typing import Callable

from telethon import TelegramClient, helpers
from telethon.network import MTProtoSender
from telethon.tl import alltlobjects, functions, types

logger = logging.getLogger("fast_mtproto")

PART_SIZE = 512 * 1024  # 512 KB — Telegram MTProto maksimal ruxsat etilgan bo'lak hajmi
DEFAULT_WORKERS = 10


class ParallelMTProtoUploader:
    """
    8 ta parallel TCP MTProto ulanish orqali katta fayllarni (2 GB gacha)
    oddiy Telethon'ga nisbatan 5x–10x tezroq Telegram serveriga yuklaydi.
    """

    def __init__(self, client: TelegramClient, workers: int = DEFAULT_WORKERS) -> None:
        self.client = client
        self.workers = max(2, min(16, workers))
        self._senders: list[MTProtoSender] = []
        self._pool_lock = asyncio.Lock()

    async def _create_worker_sender(self) -> MTProtoSender:
        dc_id = self.client.session.dc_id
        dc = await self.client._get_dc(dc_id)

        # Har bir yuklashda on-demand ochiladi; auto_reconnect=False bo'sh turganda logni to'ldirmaydi
        sender = MTProtoSender(
            self.client.session.auth_key,
            loggers=self.client._log,
            auto_reconnect=False,
        )
        await sender.connect(
            self.client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=self.client._log,
                proxy=self.client._proxy,
                local_addr=self.client._local_addr,
            )
        )
        init_req = copy.copy(self.client._init_request)
        init_req.query = functions.help.GetConfigRequest()
        await sender.send(functions.InvokeWithLayerRequest(alltlobjects.LAYER, init_req))
        return sender

    async def _ensure_pool(self, desired: int) -> list[MTProtoSender]:
        async with self._pool_lock:
            alive: list[MTProtoSender] = [s for s in self._senders if s.is_connected()]
            self._senders = alive
            missing = desired - len(self._senders)
            if missing > 0:
                results = await asyncio.gather(
                    *(self._create_worker_sender() for _ in range(missing)),
                    return_exceptions=True,
                )
                for res in results:
                    if isinstance(res, MTProtoSender):
                        self._senders.append(res)
                    else:
                        logger.warning("Parallel MTProto kanal ochishda ogohlantirish: %s", res)
            return list(self._senders)

    async def warmup(self) -> None:
        """Kanallar katta fayl yuklash boshlanganda 0.4 soniyada parallel ochiladi (bo'sh payt reconnect chiqarmaydi)."""
        logger.info("Parallel MTProto yuklagich tayyor (%s parallel kanal on-demand).", self.workers)

    async def close(self) -> None:
        async with self._pool_lock:
            for s in self._senders:
                try:
                    await s.disconnect()
                except Exception:
                    pass
            self._senders.clear()

    async def upload_file(
        self,
        file_path: Path,
        progress_hook: Callable[[int, int, float, int | None], None] | None = None,
    ) -> types.TypeInputFile:
        """
        Faylni diskdan oqimli o'qib (RAM'ni to'ldirmasdan — atigi ~12 MB bufer),
        8 ta parallel MTProto ulanishda Telegram'ga yuklaydi.
        """
        file_size = file_path.stat().st_size
        if file_size <= 0:
            raise ValueError("Bo'sh faylni yuklab bo'lmadi.")

        part_count = math.ceil(file_size / PART_SIZE)
        is_big = file_size > 10 * 1024 * 1024
        file_id = helpers.generate_random_long()

        # Kichik fayllar uchun kamroq, katta fayllar uchun 8 ta parallel kanal
        num_workers = min(self.workers, max(1, part_count))
        senders = await self._ensure_pool(num_workers)
        if not senders:
            logger.warning("Parallel kanallar ochilmadi, standart upload_file ishlatiladi.")
            return await self.client.upload_file(str(file_path))

        actual_workers = len(senders)
        total_coroutines = actual_workers

        queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(
            maxsize=total_coroutines * 3
        )

        uploaded_bytes = 0
        start_t = time.monotonic()
        worker_errors: list[BaseException] = []

        async def _producer() -> None:
            try:
                with file_path.open("rb") as fp:
                    idx = 0
                    while True:
                        if worker_errors:
                            break
                        chunk = await asyncio.to_thread(fp.read, PART_SIZE)
                        if not chunk:
                            break
                        await queue.put((idx, chunk))
                        idx += 1
            finally:
                for _ in range(total_coroutines):
                    await queue.put(None)

        async def _worker(slot_idx: int) -> None:
            nonlocal uploaded_bytes
            sender_idx = slot_idx % actual_workers
            sender = senders[sender_idx]

            while True:
                item = await queue.get()
                if item is None:
                    queue.task_done()
                    break

                part_idx, chunk = item
                try:
                    if worker_errors:
                        continue

                    if is_big:
                        req = functions.upload.SaveBigFilePartRequest(
                            file_id=file_id,
                            file_part=part_idx,
                            file_total_parts=part_count,
                            bytes=chunk,
                        )
                    else:
                        req = functions.upload.SaveFilePartRequest(
                            file_id=file_id,
                            file_part=part_idx,
                            bytes=chunk,
                        )

                    for attempt in range(4):
                        try:
                            if not sender.is_connected():
                                async with self._pool_lock:
                                    if not sender.is_connected():
                                        sender = await self._create_worker_sender()
                                        self._senders[sender_idx] = sender
                            await sender.send(req)
                            break
                        except Exception as exc:
                            if attempt == 3:
                                raise
                            logger.warning(
                                "Bo'lak #%s qayta yuborilmoqda (%s/3): %s",
                                part_idx,
                                attempt + 1,
                                exc,
                            )
                            await asyncio.sleep(0.5 * (attempt + 1))
                            async with self._pool_lock:
                                try:
                                    await sender.disconnect()
                                except Exception:
                                    pass
                                sender = await self._create_worker_sender()
                                self._senders[sender_idx] = sender

                    uploaded_bytes += len(chunk)
                    if progress_hook is not None:
                        elapsed = max(0.05, time.monotonic() - start_t)
                        speed = uploaded_bytes / elapsed
                        rem = max(0, file_size - uploaded_bytes)
                        eta = int(rem / speed) if speed > 0 else None
                        progress_hook(uploaded_bytes, file_size, speed, eta)

                except BaseException as exc:
                    worker_errors.append(exc)
                finally:
                    queue.task_done()

        logger.info(
            "Tezkor MTProto yuklash boshlandi: %.2f MB (%s bo'lak, %s parallel TCP kanal)",
            file_size / (1024 * 1024),
            part_count,
            actual_workers,
        )

        tasks = [asyncio.create_task(_producer())]
        tasks.extend(asyncio.create_task(_worker(i)) for i in range(total_coroutines))
        try:
            await asyncio.gather(*tasks)
        finally:
            # Yuklash tugagach bo'sh TCP kanallarni yopib qo'yamiz (Telegram 90s timeout loglari chiqmasligi uchun)
            await self.close()

        if worker_errors:
            logger.error("Parallel MTProto xatosi, standart upload_file ga o'tilmoqda: %s", worker_errors[0])
            return await self.client.upload_file(str(file_path))

        elapsed_total = max(0.05, time.monotonic() - start_t)
        logger.info(
            "Tezkor MTProto yuklash tugadi: %.2f MB — %.1f soniyada (o'rtacha %.2f MB/s)",
            file_size / (1024 * 1024),
            elapsed_total,
            (file_size / (1024 * 1024)) / elapsed_total,
        )

        if is_big:
            return types.InputFileBig(
                id=file_id,
                parts=part_count,
                name=file_path.name,
            )
        return types.InputFile(
            id=file_id,
            parts=part_count,
            name=file_path.name,
            md5_checksum="",
        )
