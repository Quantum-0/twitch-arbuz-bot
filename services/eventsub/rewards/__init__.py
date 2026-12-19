"""Обработчики наград канала: реестр ``REWARD_HANDLERS`` задаёт порядок маршрутизации.

Новый вид награды — новый класс ``RewardHandler``: добавляется в реестр последним
(перед ``OverlayReward``) и получает провайдер в ``container.py``; существующие
обработчики править не нужно.
"""

from services.eventsub.rewards.ai_sticker import AiStickerReward
from services.eventsub.rewards.base import RedemptionActions, RewardDeps, RewardDispatcher, RewardHandler
from services.eventsub.rewards.memealerts import MemealertsReward
from services.eventsub.rewards.overlay import OverlayReward
from services.eventsub.rewards.tts import TTSReward

__all__ = [
    "REWARD_HANDLERS",
    "AiStickerReward",
    "MemealertsReward",
    "OverlayReward",
    "RedemptionActions",
    "RewardDispatcher",
    "RewardDeps",
    "RewardHandler",
    "TTSReward",
]

# Порядок важен: выкуп достаётся первому обработчику с истинным ``matches``.
# ``OverlayReward`` подходит под любую награду и потому идёт последним.
REWARD_HANDLERS: tuple[type[RewardHandler], ...] = (MemealertsReward, AiStickerReward, TTSReward, OverlayReward)
