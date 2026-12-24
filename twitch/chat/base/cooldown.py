"""Занятие кулдауна одним шагом — общее для базовых классов команд и хендлера TTS.

Кулдаун — плата за ответ: ключ занимает тот вызов, который будет отвечать, и занимает
атомарно (``SET NX EX``). Отдельной проверки «не действует ли уже» перед записью нет:
пока ключ жив, кулдаун действует, поэтому два одновременных вызова не проходят оба.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from time import time

from twitch.state_manager import USER_TYPE, SMParam, StateManager, acquire_cooldown


@dataclass(frozen=True)
class CooldownKey:
    """Ключ кулдауна: канал, «владелец» (id зрителя либо ``COMMON_USER`` — весь канал) и команда."""

    channel: str
    user: USER_TYPE
    command: str


# Ключ, занятый текущим вызовом, и время начала, которое этот вызов в него записал
ArmedCooldown = tuple[CooldownKey, float]


async def cooldown_started_at(sm: StateManager, key: CooldownKey) -> float | None:
    """Когда начался действующий кулдаун; ``None`` — кулдауна нет."""
    started_at = await sm.get_state(channel=key.channel, user=key.user, command=key.command, param=SMParam.COOLDOWN)
    return None if started_at is None else float(started_at)


async def take_cooldown(sm: StateManager, key: CooldownKey, cooldown_sec: int) -> tuple[bool, float]:
    """Занять кулдаун. ``(True, now)`` — занят этим вызовом; ``(False, started_at)`` — действует чужой
    (``started_at`` — время его начала, для ответа «подожди N секунд»)."""
    for _ in range(2):
        now = time()
        if await acquire_cooldown(
            sm, channel=key.channel, user=key.user, command=key.command, cooldown_sec=cooldown_sec, now=now
        ):
            return True, now
        started_at = await cooldown_started_at(sm, key)
        if started_at is None:
            # Чужой ключ истёк между неудачной записью и чтением — кулдаун уже не действует
            continue
        if time() - started_at < cooldown_sec:
            return False, started_at
        # Ключ ещё жив, хотя кулдаун закончился: запас TTL у ключей прошлой версии или
        # хранилище без TTL. В проде такое бывает лишь на границе кулдауна — перезаписываем.
        # Перезапись не атомарна против конкурента: два одновременных вызова могут оба увидеть
        # устаревший ключ и оба пройти. Окно — только пока жив устаревший ключ (первая минута
        # после выкатки этой версии), а кулдаун в нём уже закончился — оба вызова законны.
        await acquire_cooldown_force(sm, key, cooldown_sec, now)
        return True, now
    # Дважды подряд «занять не вышло, а действующего нет» — пропускаем без кулдауна
    return True, time()


async def acquire_cooldown_force(sm: StateManager, key: CooldownKey, cooldown_sec: int, now: float) -> None:
    await sm.set_state(
        now,
        channel=key.channel,
        user=key.user,
        command=key.command,
        param=SMParam.COOLDOWN,
        ttl=max(1, int(cooldown_sec)),
    )


async def release_cooldowns(sm: StateManager, armed: Iterable[ArmedCooldown]) -> None:
    """Снять кулдауны, занятые текущим вызовом (команда не ответила или не занялся второй ключ).

    Снимается ключ с тем же временем начала, что записал этот вызов. Если команда выполнялась
    дольше кулдауна и ключ успел занять другой вызов — его не трогаем.
    """
    for key, started_at in armed:
        if await cooldown_started_at(sm, key) == started_at:
            await sm.del_state(channel=key.channel, user=key.user, command=key.command, param=SMParam.COOLDOWN)
