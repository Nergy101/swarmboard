# Homebrew formula for swrm (the swarmboard CLI).
#
# Lives in the tap repo `homebrew-swrm`; install with:
#   brew tap Nergy101/swrm https://github.com/Nergy101/homebrew-swrm
#   brew install swrm
#
# NOTE (release discipline): for every release, update `version`, `url` and
# `sha256` with the sdist link + checksum from the PyPI release page
# (https://pypi.org/project/swarmboard/#files), so a release can never ship
# silently unverified.
class Swrm < Formula
  include Language::Python::Virtualenv

  desc "CLI-first kanban board for agent swarms"
  homepage "https://github.com/Nergy101/swarmboard"
  url "https://files.pythonhosted.org/packages/f4/54/93a34e14101d47d25042a4bad2c0530768799e5e72193c4f65d4d0b51e4d/swarmboard-0.2.0.tar.gz"
  sha256 "4a69a0f6aad1e8ad43348a6225525f24a4b26718233bbced20fa293d929ec3a5"
  license "MIT"

  depends_on "python@3.12"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_includes shell_output("#{bin}/swrm --version"), "swrm"
  end
end
