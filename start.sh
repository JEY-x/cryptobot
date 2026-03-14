#!/bin/bash
echo "Installing packages..."
pip3 install -r requirements.txt
echo ""
echo "Starting Tiny Candle Trading App..."
echo "Open your browser at: http://localhost:5000"
echo ""
python3 server.py
