@echo off
echo Installing packages...
pip install -r requirements.txt
echo.
echo Starting Tiny Candle Trading App...
echo Open your browser at: http://localhost:5000
echo.
python server.py
pause
