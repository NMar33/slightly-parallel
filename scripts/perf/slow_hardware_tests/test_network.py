from scenarios import run_case


def test_slow_network(tmp_path, record_property):
    run_case(tmp_path, "network", record_property=record_property)
