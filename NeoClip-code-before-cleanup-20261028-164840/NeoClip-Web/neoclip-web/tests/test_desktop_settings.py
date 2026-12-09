"""Neoclip.exe settings, preview-quality mapping and Windows compatibility helpers."""
import os
import sys

import pytest

from desktop import settings as config


@pytest.fixture()
def folders(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCLIP_HOME", str(tmp_path / "home"))
    videos = tmp_path / "videos"
    videos.mkdir()
    return dict(config.defaults(), input_folder=str(videos),
                output_folder=str(tmp_path / "clips"), data_folder=str(tmp_path / "data"))


def test_valid_settings_create_output_and_data(folders, tmp_path):
    result = config.validate(folders, create=True)
    assert result["ok"], result["errors"]
    assert (tmp_path / "clips").is_dir() and (tmp_path / "data").is_dir()


@pytest.mark.parametrize("key", ["output_folder", "data_folder"])
def test_folder_inside_video_folder_rejected(folders, key):
    folders[key] = os.path.join(folders["input_folder"], "inner")
    assert key in config.validate(folders)["errors"]


def test_output_same_as_input_rejected(folders):
    folders["output_folder"] = folders["input_folder"]
    assert "output_folder" in config.validate(folders)["errors"]


def test_output_containing_input_rejected(folders, tmp_path):
    folders["output_folder"] = str(tmp_path)
    assert "output_folder" in config.validate(folders)["errors"]


def test_missing_input_rejected(folders, tmp_path):
    folders["input_folder"] = str(tmp_path / "missing")
    assert "input_folder" in config.validate(folders)["errors"]


@pytest.mark.parametrize("field,value", [
    ("proxy_height", 300), ("proxy_video_kbps", 50), ("proxy_video_kbps", 50000),
    ("proxy_audio_kbps", 100), ("proxy_retention_days", 0), ("hardware", "voodoo"),
    ("pause_mode", "sleep"), ("audio_only_size", "10x10"), ("cpu_threads", 0),
])
def test_invalid_values_rejected(folders, field, value):
    folders[field] = value
    assert field in config.validate(folders)["errors"]


def test_custom_ffmpeg_folder_must_contain_both_programs(folders, tmp_path):
    folders["ffmpeg_folder"] = str(tmp_path)
    assert "ffmpeg_folder" in config.validate(folders)["errors"]


def test_large_preview_warns(folders):
    folders["proxy_height"] = 1080
    result = config.validate(folders)
    assert result["ok"] and any("1080p" in w for w in result["warnings"])


def test_save_load_round_trip_and_corrupt_file(folders):
    config.save(dict(folders, proxy_height=480, extra_key="dropped"))
    loaded, first = config.load()
    assert not first and loaded["proxy_height"] == 480 and "extra_key" not in loaded
    config.settings_path().write_text("{not json", encoding="utf-8")
    loaded, first = config.load()
    assert first and loaded["proxy_height"] == 240
    assert config.settings_path().with_suffix(".corrupt.json").exists()


def test_normalize_coerces_types():
    result = config.normalize({"proxy_height": "720", "allow_delete": 0, "cpu_threads": "x"})
    assert result["proxy_height"] == 720 and result["allow_delete"] is False
    assert result["cpu_threads"] == config.defaults()["cpu_threads"]


@pytest.mark.parametrize("height,kbps", [(240, 1000), (360, 1500), (720, 4000), (1080, 8000)])
def test_recommended_bitrate(folders, height, kbps):
    env = config.backend_env(dict(folders, proxy_height=height), None)
    assert env["NEOCLIP_PROXY_HEIGHT"] == str(height)
    assert env["NEOCLIP_PROXY_VIDEO_KBPS"] == str(kbps)


def test_custom_bitrate_and_audio(folders):
    env = config.backend_env(dict(folders, proxy_video_kbps=900, proxy_audio_kbps=128), None)
    assert env["NEOCLIP_PROXY_VIDEO_KBPS"] == "900" and env["NEOCLIP_PROXY_AUDIO_KBPS"] == "128"


def test_pipeline_choice():
    base = config.defaults()
    detected = {"nvidia": {"available": False}, "intel": {"available": True},
                "amd": {"available": False}}
    assert config.pipelines(dict(base, hardware="auto"), detected) == ["qsv"]
    assert config.pipelines(dict(base, hardware="nvidia"), detected) == ["cuda", "upload", "nvenc"]
    assert config.pipelines(dict(base, hardware="cpu"), detected) == []
    assert config.backend_env(dict(base, hardware="cpu"), detected)["NEOCLIP_PIPELINES"] == "cpu"


def test_proxy_quality_env_and_cache_names(monkeypatch):
    import importlib

    import app.proxies as proxies
    monkeypatch.setenv("NEOCLIP_PROXY_HEIGHT", "480")
    monkeypatch.setenv("NEOCLIP_PROXY_VIDEO_KBPS", "2000")
    monkeypatch.setenv("NEOCLIP_PROXY_AUDIO_KBPS", "128")
    monkeypatch.setenv("NEOCLIP_PIPELINES", "qsv,cpu,amf")
    try:
        reloaded = importlib.reload(proxies)
        assert reloaded.PROXY_HEIGHT == 480 and reloaded.PROXY_VIDEO_KBPS == 2000
        assert reloaded.proxy_cache_suffix() == "-q480p-2000k-a128k"
        modes = [mode for mode, _ in reloaded.PIPELINES]
        assert modes == ["qsv", "amf", "cpu"]
        _, output = reloaded.pipeline_args("cpu", 480)
        assert "2000k" in " ".join(output)
    finally:
        for name in ("NEOCLIP_PROXY_HEIGHT", "NEOCLIP_PROXY_VIDEO_KBPS",
                     "NEOCLIP_PROXY_AUDIO_KBPS", "NEOCLIP_PIPELINES"):
            monkeypatch.delenv(name, raising=False)
        reloaded = importlib.reload(proxies)
    assert reloaded.PROXY_HEIGHT == 240 and reloaded.proxy_cache_suffix() == ""


def test_hardware_fallbacks_end_at_cpu():
    from app.proxies import fallback_for, video_codec_args
    for mode in ("cuda", "upload", "nvenc", "qsv", "amf"):
        seen, current = set(), mode
        while current and current != "cpu":
            assert current not in seen
            seen.add(current)
            current = fallback_for(current)
        assert current == "cpu"
    assert "h264_qsv" in video_codec_args("qsv", 360)
    assert "h264_amf" in video_codec_args("amf", 360)
    assert "libx264" in video_codec_args("cpu", 360)


def test_lock_file_is_exclusive(tmp_path):
    from app.platform_compat import lock_file, unlock_file
    path = tmp_path / "lock"
    with open(path, "a+") as first, open(path, "a+") as second:
        lock_file(first, blocking=False)
        with pytest.raises(BlockingIOError):
            lock_file(second, blocking=False)
        unlock_file(first)
        lock_file(second, blocking=False)
        unlock_file(second)


def test_helper_command_frozen_and_source(monkeypatch):
    from app import platform_compat
    source = platform_compat.helper_command("library_scan", "a")
    assert source[0] == sys.executable and source[-2].endswith("library_scan.py")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    command = platform_compat.helper_command("library_scan", "a", "b")
    assert command == [sys.executable, "--neoclip-helper", "library_scan", "a", "b"]
