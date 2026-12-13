#!/bin/bash
set -e
echo "Installing NI-VISA on Linux..."
sudo apt update
sudo apt install -y ni-visa ni-hwcfg-utility
sudo dkms autoinstall
# Add current user to dialout group for USB access
sudo usermod -aG dialout $USER
echo "NI-VISA installation complete. Please log out and back in for group changes to take effect."
