import copy
import tempfile
import unittest
from pathlib import Path

from research.small_mvp.artifacts import RESULTS, confined
from research.small_mvp.core import Config
from research.small_mvp.data import load_dataset
from research.small_mvp.synthetic import generate


class LocalCase(unittest.TestCase):
    def setUp(self):
        confined(RESULTS).mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="test_", dir=RESULTS)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)


class GeneratedCase(LocalCase):
    @classmethod
    def setUpClass(cls):
        confined(RESULTS).mkdir(exist_ok=True)
        cls.fixture_temp = tempfile.TemporaryDirectory(prefix="test_fixture_", dir=RESULTS)
        cls.addClassCleanup(cls.fixture_temp.cleanup)
        folder = Path(cls.fixture_temp.name)
        info = generate(folder)
        cls.original = load_dataset(folder)
        cls.config = Config(info["train_end"], info["validation_end"])

    def dataset(self):
        return copy.deepcopy(self.original)
