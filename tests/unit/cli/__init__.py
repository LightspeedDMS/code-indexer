from click.testing import CliRunner


def separate_stderr_runner() -> CliRunner:
    runner = CliRunner()
    # ^ external Click < 8.2 requires mix_stderr=False for separate stderr
    if hasattr(runner, "mix_stderr"):
        runner.mix_stderr = False
    return runner
