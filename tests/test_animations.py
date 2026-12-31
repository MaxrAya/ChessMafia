from PIL import Image

from bot.photos import EVENT_ANIMATIONS, animation_for


def test_event_animations_are_small_looping_gifs():
    assert EVENT_ANIMATIONS
    for key in EVENT_ANIMATIONS:
        path = animation_for(key)
        assert path is not None
        assert path.stat().st_size < 10 * 1024 * 1024
        with Image.open(path) as animation:
            assert animation.format == "GIF"
            assert animation.n_frames >= 16
            assert animation.info["loop"] == 0
            assert animation.info["duration"] == 100
