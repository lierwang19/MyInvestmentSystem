import json
from pathlib import Path
import shutil
import tempfile
import unittest

from operations.tdx_runtime import ROOT, activate, build, current, files, verify


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        (self.root/'data').mkdir()
        for source in files(ROOT):
            target=self.root/source.relative_to(ROOT)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,target)

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_is_deterministic_and_changes_require_activation(self):
        first=build(self.root)
        self.assertEqual(build(self.root),first)
        activate(self.root,first)
        source=self.root/'scripts/tools/tdx_observation.py'
        source.write_text(source.read_text()+'\n# new release\n')
        second=build(self.root)
        self.assertNotEqual(first,second)
        self.assertEqual(current(self.root)['version'],first)
        activate(self.root,second)
        self.assertEqual(current(self.root)['previous'],first)
        activate(self.root,first)
        self.assertEqual(current(self.root)['version'],first)

    def test_modified_source_or_added_bytecode_is_rejected(self):
        version=build(self.root)
        release=verify(self.root,version)
        source=release/'scripts/tools/tdx_observation.py'
        source.chmod(0o644)
        original=source.read_bytes()
        source.write_bytes(original+b'\n# tampered\n')
        with self.assertRaisesRegex(ValueError,'content changed'):
            activate(self.root,version)
        source.write_bytes(original)
        (source.parent/'unexpected.pyc').write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError,'Unexpected'):
            verify(self.root,version)

    def test_changed_data_binding_and_path_injection_are_rejected(self):
        version=build(self.root)
        release=verify(self.root,version)
        (release/'data').unlink()
        (release/'data').symlink_to('/tmp')
        with self.assertRaisesRegex(ValueError,'binding changed'):
            activate(self.root,version)
        with self.assertRaisesRegex(ValueError,'identifier'):
            verify(self.root,'../outside')
