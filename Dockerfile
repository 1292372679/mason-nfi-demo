FROM freqtradeorg/freqtrade:stable
COPY config.json /freqtrade/config.json
RUN chmod 666 /freqtrade/config.json && mkdir -p /freqtrade/user_data/strategies && curl -sL -o /freqtrade/user_data/strategies/NostalgiaForInfinityX8.py https://raw.githubusercontent.com/iterativv/NostalgiaForInfinity/main/NostalgiaForInfinityX8.py
ENTRYPOINT []
CMD ["sh","-c","python3 -c \"import json,os; p='/freqtrade/config.json'; c=json.load(open(p)); c['api_server']={'enabled':True,'listen_ip_address':'0.0.0.0','listen_port':3000,'username':os.environ.get('FT_USER',''),'password':os.environ.get('FT_PASS',''),'jwt_secret_key':os.environ.get('FT_JWT',''),'CORS_origins':['*']}; json.dump(c,open(p,'w'),indent=2)\" && exec freqtrade trade --config /freqtrade/config.json --strategy NostalgiaForInfinityX8 --userdir /freqtrade/user_data"]
