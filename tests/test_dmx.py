from smartlife_sacn.dmx import FixtureState, extract_channels, render_fixture_state


def test_render_rgb_mode():
    frame = bytes([255, 128, 64] + [0] * 509)
    assert render_fixture_state("rgb", 1, frame) == FixtureState(power=True, mode="colour", r=255, g=128, b=64)

    zero_frame = bytes(512)
    assert render_fixture_state("rgb", 1, zero_frame, blackout_turns_off=True) == FixtureState(power=False)
    assert render_fixture_state("rgb", 1, zero_frame, blackout_turns_off=False) == FixtureState(
        power=True, mode="colour", r=0, g=0, b=0
    )


def test_render_dimmer_rgb_scaling():
    frame = bytearray(512)
    frame[0:4] = bytes([128, 255, 100, 0])
    state = render_fixture_state("dimmer_rgb", 1, frame)
    assert state == FixtureState(power=True, mode="colour", r=128, g=50, b=0)

    # Zero dimmer -> power off
    frame[0] = 0
    assert render_fixture_state("dimmer_rgb", 1, frame) == FixtureState(power=False)


def test_render_dimmer_rgb_cct_white_and_color():
    frame = bytearray(512)
    # White channel dominates RGB -> Tuya white mode
    frame[10:16] = bytes([255, 0, 0, 0, 200, 128])
    white_state = render_fixture_state("dimmer_rgb_cct", 11, frame)
    assert white_state == FixtureState(power=True, mode="white", white_brightness=78, white_temp=50)

    # RGB dominates White -> Tuya colour mode
    frame[10:16] = bytes([255, 255, 0, 128, 50, 0])
    color_state = render_fixture_state("dimmer_rgb_cct", 11, frame)
    assert color_state == FixtureState(power=True, mode="colour", r=255, g=0, b=128)


def test_extract_channels_short_frame():
    assert extract_channels("dimmer_rgb", 510, bytes(512)) is None
    assert extract_channels("dimmer_rgb", 509, bytes(512)) == [0, 0, 0, 0]
