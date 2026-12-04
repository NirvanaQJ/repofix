import unittest
from tests.test_more import ChunkedEvenTests

suite = unittest.defaultTestLoader.loadTestsFromTestCase(ChunkedEvenTests)
assert suite.countTestCases() == 8, 'expected eight fixed-base regression cases'
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not result.wasSuccessful())
