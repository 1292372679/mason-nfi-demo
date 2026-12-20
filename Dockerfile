FROM freqtradeorg/freqtrade:stable
COPY config.json /freqtrade/config.json
RUN mkdir -p /freqtrade/user_data/strategies && curl -sL -o /freqtrade/user_data/strategies/NostalgiaForInfinityX8.py https://raw.githubusercontent.com/iterativv/NostalgiaForInfinity/main/NostalgiaForInfinityX8.py
CMD ["trade", "--config", "/freqtrade/config.json", "--strategy", "NostalgiaForInfinityX8", "--userdir", "/freqtrade/user_data"]
