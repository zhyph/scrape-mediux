"""Smoke test confirming pytest can collect and import the project's modules."""

import modules.config
import modules.data_processor
import modules.file_manager
import modules.intelligent_cache
import modules.media_processing
import modules.orchestrator
import modules.scheduler


def test_modules_import():
    assert modules.config
    assert modules.data_processor
    assert modules.file_manager
    assert modules.intelligent_cache
    assert modules.media_processing
    assert modules.orchestrator
    assert modules.scheduler
