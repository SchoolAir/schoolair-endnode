"""tests/test_smart_led.py — the flower's single smart LED (smart_led.py)."""

import re
from pathlib import Path

import smart_led as sl

ROOT = Path(__file__).resolve().parent.parent


def _bits(frame: bytes) -> str:
    """The LED bits a frame carries: one SPI byte per bit, leading/trailing 0x00 dropped."""
    body = frame[1:-1]
    assert frame[0] == 0 and frame[-1] == 0
    assert all(b in (sl._ZERO, sl._ONE) for b in body)
    return "".join("1" if b == sl._ONE else "0" for b in body)


def test_pulse_widths_fit_the_ws2812_at_6_25_mhz():
    bit_ns = 1e9 / 6_250_000                       # what the kernel makes of SPI_HZ at core 250 MHz
    high = lambda byte: bin(byte).count("1") * bit_ns
    assert bin(sl._ZERO)[2:].startswith("11") and high(sl._ZERO) == 320       # T0H 400 +/- 150
    assert high(sl._ONE) == 800                                               # T1H 800 +/- 150
    assert 1.25e3 - 600 <= 8 * bit_ns <= 1.25e3 + 600


def test_colour_goes_out_green_first_most_significant_bit_first():
    assert _bits(sl._encode((1, 2, 3))) == f"{2:08b}{1:08b}{3:08b}"
    assert _bits(sl._encode((255, 0, 128), "RGB")) == f"{255:08b}{0:08b}{128:08b}"


def test_rgbw_leds_get_32_bits_with_white_off():
    assert _bits(sl._encode((9, 8, 7), "GRBW")) == f"{8:08b}{9:08b}{7:08b}{0:08b}"


def test_each_state_has_its_own_colour_and_never_exceeds_the_peak():
    for state in sl.COLOURS:
        for i in range(0, 300):
            rgb = sl._rgb(state, i * 0.025)
            assert all(0 <= c <= sl.PEAK for c in rgb), (state, rgb)
    assert sl._rgb("no_sensor", 0)[0] == sl.PEAK and sl._rgb("no_sensor", 0)[2] == 0   # amber
    assert sl._rgb("error", 0.05) == (sl.PEAK, 0, 0)                                 # red
    assert sl._rgb("error", 0.5) == (0, 0, 0)


def test_breathe_reaches_the_peak_and_goes_dark():
    levels = [sl._level("ok", i * 0.025) for i in range(int(sl.ls.OK_CYCLE_S / 0.025))]
    assert max(levels) > 0.99 and min(levels) == 0
    assert abs(sl._level("ok", 1.0) - sl._level("ok", 1.0 + sl.ls.OK_CYCLE_S)) < 1e-9   # repeats


def test_double_blink_matches_the_plain_led():
    on = [t / 100 for t in range(235) if sl._level("ap", t / 100)]
    assert on == [t / 100 for t in list(range(0, 10)) + list(range(25, 35))]


def test_every_state_led_status_can_resolve_has_a_colour():
    assert set(sl.COLOURS) == sl.ls._VALID_STATES


def test_no_spi_device_means_a_quiet_exit(tmp_path):
    assert sl._open_spi(str(tmp_path / "spidev0.0"), wait_s=0) is None


def test_colour_order_file(tmp_path, monkeypatch):
    cfg = tmp_path / "schoolair-smart-led"
    monkeypatch.setattr(sl, "CONFIG_FILE", str(cfg))
    assert sl._colour_order() == "GRB"
    cfg.write_text("grbw\n")
    assert sl._colour_order() == "GRBW"
    cfg.write_text("nonsense")
    assert sl._colour_order() == "GRB"


def test_spi_speed_ioctl_number():
    # _IOW('k', 4, __u32): write | size 4 | type 'k' | nr 4
    assert sl.SPI_IOC_WR_MAX_SPEED_HZ == (1 << 30) | (4 << 16) | (ord("k") << 8) | 4


def test_service_runs_on_flower_units_only():
    unit = (ROOT / "deploy/schoolair-smart-led.service").read_text()
    assert "ConditionPathExists=/etc/schoolair-flower-fitted" in unit
    assert "smart_led.py" in unit and "pigpiod" not in unit.split("[Service]")[1]


def test_setup_installs_it_and_turns_spi_on_for_flowers():
    setup = (ROOT / "schoolair_setup.sh").read_text()
    assert re.search(r"for svc in .*schoolair-smart-led\.service", setup)
    assert "systemctl enable schoolair-smart-led.service" in setup
    block = setup[setup.index("The flower's smart LED"):]
    block = block[:block.index("\nfi\n") + 4]
    assert "/etc/schoolair-flower-fitted" in block
    assert '"dtparam=spi=on"' in block and '"core_freq=250"' in block
    # after detect_flower.sh has decided whether a flower is fitted
    assert setup.index('bash "${SCHOOLAIR_DIR}/detect_flower.sh"') < setup.index("The flower's smart LED")


def test_detect_flower_starts_and_stops_it():
    script = (ROOT / "detect_flower.sh").read_text()
    fitted = script[script.index('touch "$FLOWER_MARKER"'):script.index("elif")]
    gone = script[script.index('rm -f "$FLOWER_MARKER"'):]
    assert "start --no-block schoolair-smart-led.service" in fitted
    assert "stop --no-block schoolair-smart-led.service" in gone


def test_patterns_are_precomputed_one_cycle_long():
    assert len(sl._frames("ok", "GRB")) == round(sl.ls.OK_CYCLE_S / sl.FRAME_S)
    assert len(sl._frames("no_sensor", "GRB")) == 1
    error = sl._frames("error", "GRB")
    assert error[0] == sl._encode((sl.PEAK, 0, 0)) and error[-1] == sl._encode((0, 0, 0))


def test_the_loop_sleeps_until_the_colour_changes():
    error = sl._frames("error", "GRB")                    # on 100 ms, off 900 ms
    assert abs(sl._next_change_s(error, 0) - 0.1) < 1e-9
    assert abs(sl._next_change_s(error, 4) - 0.9) < 1e-9
    steady = sl._frames("no_sensor", "GRB")
    assert sl._next_change_s(steady, 0) == sl.FRAME_S
