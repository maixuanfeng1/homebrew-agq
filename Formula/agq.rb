class Agq < Formula
  desc "Check Google Antigravity model quotas from the terminal"
  homepage "https://github.com/maixuanfeng1/homebrew-agq"
  url "https://github.com/maixuanfeng1/homebrew-agq.git",
      using:    :git,
      tag:      "v0.1.0",
      revision: "84754f87a6622b3e4a86319358ae121cfc471916"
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
    (bin/"agq").write_env_script python, %("#{launcher}"), {}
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
  end
end
