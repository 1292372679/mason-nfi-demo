FROM freqtradeorg/freqtrade:stable
COPY config.json /freqtrade/config.json
RUN mkdir -p /freqtrade/user_data/strategies && curl -sL -o /freqtrade/user_data/strategies/NostalgiaForInfinityX8.py https://raw.githubusercontent.com/iterativv/NostalgiaForInfinity/main/NostalgiaForInfinityX8.py
ENTRYPOINT []
CMD ["sh", "-c", "python3 -m http.server 3000 --bind 0.0.0.0 >/dev/null 2>&1 & exec freqtrade trade --config /freqtrade/config.json --strategy NostalgiaForInfinityX8 --userdir /freqtrade/user_data"]
