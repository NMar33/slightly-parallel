from scenarios import run_case


def test_slow_disk(tmp_path, record_property):
    run_case(tmp_path, "disk", record_property=record_property)
