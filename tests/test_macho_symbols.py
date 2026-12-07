import sys
import unittest
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "hopper-disassembler-analysis/scripts")
)
from macho_patterns import exported_symbols


class ExportSymbolTests(unittest.TestCase):
    def test_defined_export_is_relative_to_image_base(self):
        blob = b"\0\1_foo\0\x08" + b"\2\0\x10\0"
        self.assertEqual(exported_symbols(blob, 0x1000), [("_foo", 0x1010)])

    def test_reexports_are_not_reported_as_local_definitions(self):
        blob = b"\0\1_foo\0\x08" + b"\3\x08\1\0\0"
        self.assertEqual(exported_symbols(blob, 0x1000), [])

    def test_cycles_and_truncated_edges_fail(self):
        for blob in (b"\0\1x\0\0", b"\0\1x", b"\x80"):
            with self.subTest(blob=blob), self.assertRaises(ValueError):
                exported_symbols(blob, 0x1000)


if __name__ == "__main__":
    unittest.main()
