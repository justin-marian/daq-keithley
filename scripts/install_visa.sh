#!/bin/bash
# Optional NI-VISA installation (requires the NI APT repository):
# sudo apt install -y ni-visa ni-hwcfg-utility
# sudo dkms autoinstall
# Use ResourceManager("@ivi") if using NI-VISA.
set -e

echo "Installing NI-VISA on Linux..."
sudo apt update
sudo apt install -y curl ni-visa ni-hwcfg-utility
sudo dkms autoinstall
sudo usermod -aG dialout "$USER"

if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi

echo "Installation complete. Log out and back in for group and PATH changes."
