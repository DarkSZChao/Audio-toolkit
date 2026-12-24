"""用临时目录和内存 ZIP 验证首次安装、缓存及失败后的重试。"""
from contextlib import redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from audio_toolkit import bootstrap, mp3rgain


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.build = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / '.build'
        self.target = self.build / 'bin' / 'mp3rgain.exe'
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.binary = b'test portable program'
        buf = BytesIO()
        with ZipFile(buf, 'w') as archive:
            archive.writestr('tools/mp3rgain.exe', self.binary)
            archive.writestr('extra.txt', 'ignore')
        self.archive = buf.getvalue()
        self.hashes = sha256(self.archive).hexdigest(), sha256(self.binary).hexdigest()
        self.enterContext(patch.dict(mp3rgain.HASHES, {'x86_64': self.hashes}))
        self.enterContext(patch.object(mp3rgain.platform, 'machine', return_value='AMD64'))
        self.enterContext(patch.object(bootstrap, 'ensure_packages'))
        install = mp3rgain.ensure_installed
        self.enterContext(patch.object(mp3rgain, 'ensure_installed', side_effect=lambda: install(self.build)))

    def test_install_and_reuse(self):
        with patch.object(mp3rgain, 'download', return_value=self.binary) as download:
            bootstrap.main()
            self.assertTrue(mp3rgain.verified(self.target))
            bootstrap.main()
            download.assert_called_once_with('x86_64')

    def test_offline_then_retry(self):
        with patch.object(mp3rgain, 'download', side_effect=[OSError('offline'),
                          subprocess.TimeoutExpired('curl', 25), self.binary]):
            bootstrap.main()
            bootstrap.main()
            self.assertFalse(self.target.exists())
            self.assertIn('下次启动会重试', self.output.getvalue())
            bootstrap.main()
            self.assertTrue(mp3rgain.verified(self.target))

    def test_wrong_binary_keeps_previous_file(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b'old')
        with patch.object(mp3rgain, 'download', return_value=b'wrong'):
            bootstrap.main()
        self.assertIn('程序校验失败', self.output.getvalue())
        self.assertEqual(self.target.read_bytes(), b'old')
        self.assertFalse(mp3rgain.verified(self.target))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_zip_hash_before_extraction(self):
        with (patch.object(Path, 'is_file', return_value=True),
              patch.object(mp3rgain.subprocess, 'run') as curl):
            curl.return_value = subprocess.CompletedProcess([], 0, stdout=b'not a zip')
            with self.assertRaisesRegex(ValueError, '压缩包校验失败'):
                mp3rgain.download('x86_64')
            curl.return_value = subprocess.CompletedProcess([], 0, stdout=self.archive)
            self.assertEqual(mp3rgain.download('x86_64'), self.binary)
            self.assertIn('windows-x86_64.zip', curl.call_args.args[0][-1])

    def test_arm64_and_unknown_architecture(self):
        with (patch.object(mp3rgain.platform, 'machine', return_value='ARM64'),
              patch.dict(mp3rgain.HASHES, {'arm64': self.hashes}),
              patch.object(mp3rgain, 'download', return_value=self.binary) as download):
            bootstrap.main()
            download.assert_called_once_with('arm64')
        with (patch.object(mp3rgain.platform, 'machine', return_value='other'),
              patch.object(mp3rgain, 'download') as download):
            bootstrap.main()
            download.assert_not_called()
            self.assertFalse(mp3rgain.verified(self.target))
