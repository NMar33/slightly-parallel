from scenarios import run_case


def test_slow_cpu(tmp_path, record_property):
    run_case(tmp_path, "cpu", record_property=record_property)
