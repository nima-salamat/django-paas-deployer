from deployments.core.manager.image_manager import _build_stream_failure_diagnostics, _safe_build_output_text


def test_build_output_redacts_credentials_and_limits_length():
    value = (
        "GET https://build-user:very-secret@packages.example/simple "
        "?access_token=abc123 PASSWORD=topsecret "
        "Authorization: Bearer super-secret"
    )
    result = _safe_build_output_text(value, max_chars=200)

    assert "build-user:very-secret" not in result
    assert "abc123" not in result
    assert "topsecret" not in result
    assert "super-secret" not in result
    assert "packages.example/simple" in result
    assert len(result) <= 200


def test_build_stream_failure_diagnostics_preserve_sanitized_docker_cause():
    diagnostics = _build_stream_failure_diagnostics([
        {"stream": "Step 4/6 : RUN pip install private-package\n"},
        {"stream": "ERROR: 401 from https://build-user:very-secret@packages.example/simple\n"},
        {"errorDetail": {"message": "process exited with code 1"}},
    ])

    assert diagnostics["docker_build_error"] == "process exited with code 1"
    assert any("private-package" in line for line in diagnostics["docker_build_output_tail"])
    assert any("ERROR: 401 from https://[REDACTED]@packages.example/simple" in line for line in diagnostics["docker_build_output_tail"])
    assert all("very-secret" not in line for line in diagnostics["docker_build_output_tail"])


def test_build_stream_failure_diagnostics_are_bounded():
    diagnostics = _build_stream_failure_diagnostics([
        {"stream": f"build output line {index}"} for index in range(50)
    ])

    assert len(diagnostics["docker_build_output_tail"]) <= 12
    assert diagnostics["docker_build_output_tail"][-1] == "build output line 49"
