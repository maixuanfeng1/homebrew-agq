class Agq < Formula
  desc "Check Google Antigravity model quotas from the terminal"
  homepage "https://github.com/maixuanfeng1/homebrew-agq"
  url "https://github.com/maixuanfeng1/homebrew-agq.git",
      using:    :git,
      tag:      "v0.2.2",
      revision: "3d547613600f6ed74a8ce6a77e25441ede2c6df7"
  license "MIT"

  depends_on "python@3.15"

  def install
    python = Formula["python@3.15"].opt_bin/"python3.15"
    libexec.install "src/agq"
    launcher = libexec/"agq-launcher.py"
    launcher.write <<~PYTHON
      import sys
      from pathlib import Path

      sys.path.insert(0, str(Path(__file__).resolve().parent))
      from agq.cli import main

      raise SystemExit(main())
    PYTHON
    (bin/"agq").write_env_script python, %Q("#{launcher}"), {}
  end

  def caveats
    <<~EOS
      Install and sign in to the official Antigravity CLI (agy) before your first quota check.
      https://antigravity.google/docs/getting-started?tab=cli
    EOS
  end

  test do
    ENV["PYTHONSAFEPATH"] = "1"
    assert_equal "agq #{version}", shell_output("#{bin}/agq --version").strip
    assert_match "--system", shell_output("#{bin}/agq --help")
  end
end
