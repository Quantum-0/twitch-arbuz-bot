import logging

logger = logging.getLogger(__name__)


class ImageResizer:
    @staticmethod
    async def resize(input_image: bytes, resolution: tuple[int, int] = (100, 100)) -> bytes:  # noqa: ARG004
        logger.info("Resizer is not implemented")
        return input_image
