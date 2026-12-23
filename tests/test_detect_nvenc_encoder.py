"""detect_nvenc_encoder 两段式探测测试（离线，mock ffmpeg 输出与探测返回码）。"""

from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from Common.video_utils.probe import detect_nvenc_encoder

_ENCODERS_STDOUT = " E... av1_nvenc  NVENC AV1 ...\n E... hevc_nvenc  NVENC HEVC ...\n E... h264_nvenc  NVENC H264 ...\n"


def _fake_run(encoders_stdout: str, probe_ok: set[str]):
    """按命令特征区分两种调用：含 -encoders → 列表响应；含 -c:v → 探测返回码响应。"""

    def _run(cmd, *args, **kwargs):
        if "-encoders" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=encoders_stdout)
        # 编码探测命令：找到 -c:v 的下一个元素即被测编码器
        codec = cmd[cmd.index("-c:v") + 1]
        return subprocess.CompletedProcess(cmd, returncode=0 if codec in probe_ok else 1)
    return _run


class DetectNvencEncoderTest(unittest.TestCase):
    """两段式择优与回退。"""

    def _patch_which(self):
        # ffmpeg 必须在 PATH 中找到，才进入探测分支
        return mock.patch("Common.video_utils.probe.shutil.which", return_value="ffmpeg")

    def test_av1_probe_pass_wins(self):
        run = _fake_run(_ENCODERS_STDOUT, {"av1_nvenc"})
        with self._patch_which(), mock.patch("Common.video_utils.probe.subprocess.run", run):
            self.assertEqual(detect_nvenc_encoder(), "av1_nvenc")

    def test_av1_listed_but_probe_fails_falls_to_hevc(self):
        # 编译期列表含 av1_nvenc 但真机探测失败（如 3090），hevc 探测通过
        run = _fake_run(_ENCODERS_STDOUT, {"hevc_nvenc"})
        with self._patch_which(), mock.patch("Common.video_utils.probe.subprocess.run", run):
            self.assertEqual(detect_nvenc_encoder(), "hevc_nvenc")

    def test_h264_only_probe_pass(self):
        run = _fake_run(" E... h264_nvenc  NVENC H264 ...\n", {"h264_nvenc"})
        with self._patch_which(), mock.patch("Common.video_utils.probe.subprocess.run", run):
            self.assertEqual(detect_nvenc_encoder(), "h264_nvenc")

    def test_all_probes_fail_returns_none(self):
        run = _fake_run(_ENCODERS_STDOUT, set())
        with self._patch_which(), mock.patch("Common.video_utils.probe.subprocess.run", run):
            self.assertIsNone(detect_nvenc_encoder())

    def test_no_candidate_no_probe_invoked(self):
        run = mock.MagicMock(side_effect=_fake_run(" E... libx264 ...\n", set()))
        with self._patch_which(), mock.patch("Common.video_utils.probe.subprocess.run", run):
            self.assertIsNone(detect_nvenc_encoder())
        # 只允许一次 -encoders 预筛调用，编码探测零调用
        self.assertEqual(run.call_count, 1)
        self.assertIn("-encoders", run.call_args[0][0])

    def test_ffmpeg_missing_returns_none(self):
        with mock.patch("Common.video_utils.probe.shutil.which", return_value=None):
            self.assertIsNone(detect_nvenc_encoder())


if __name__ == "__main__":
    unittest.main()
