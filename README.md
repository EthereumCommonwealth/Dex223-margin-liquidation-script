# Position Liquidation Tool
## 1. First run
### 1.1. Install Docker for your OS
You can download Docker [here](https://docs.docker.com/engine/install/ubuntu/)</br>
Just choose your OS and follow the  instructions there to install it.<br>
Make sure you have both Docker and Docker Compose installed. If you don’t, go ahead and set them up. To check if they’re installed, run these commands in your terminal:
```bash
docker -v
docker compose version
```

### 1.2. Clone the repository
```bash
git clone <REPO_URL>
cd <REPO_NAME>
```
### 1.3. Make environment file
Near the `docker-compose.yml` file, create a `.env` file with the following content:
You should add ETH to wallet address.
```env
POSTGRES_USER=<DB_USER>
POSTGRES_PASSWORD=<DB_PASSWORD>
POSTGRES_PORT=<DB_PORT>
POSTGRES_DB=<DB_NAME>
PRIVATE_KEY=<PRIVET_KEY_YOU_WALLET_ADDRESS>
MARGIN_MODULE_ADDRESS=<MARGIN_MODULE_ADDRESS>
HTTP_RPC_URL=<RPC_URL>
# Optional
SWEEP_EVERY_BLOCKS=5
LIQUIDATION_BUY_LIMITS=
LIQUIDATION_BUY_DAILY_LIMITS=
LIQUIDATION_PRICE_PAIRS=
```
Use only letters, digits, `-`, `_` and `.` in `POSTGRES_USER` and `POSTGRES_PASSWORD`. They become part of a URL, and
characters such as `@`, `:`, `/`, `#` or `%` stop the service, with an error that can show part of the password.

`SWEEP_EVERY_BLOCKS`: check every open position each this many blocks (0 disables). Prices also move with no
pool event, so this is what notices a Chainlink update. One RPC call per open position.

`LIQUIDATION_*`: see "Buying the holdings" below. Empty means the service never buys.

### 1.3. Build docker image and run the container
```bash
docker compose -f docker-compose.yml --build up -d
```


### Buying the holdings
A liquidation sells the position's holdings into the Dex223 pool, for at least 95% of the oracle's price. When the
pool is too shallow or its price is off, that sale reverts and the loan stays open. The margin module with
`liquidateBuy` then lets the liquidator buy the holdings itself at 97% of the liquidation price.

The service does this only for base assets listed in `LIQUIDATION_BUY_LIMITS`. Each of them also needs a daily limit
and a market price pair, or the service does not start. Entries are `<token address>=<value>`, comma separated:
```env
LIQUIDATION_BUY_LIMITS=0xFC86A38E97F63852B49b61d44Eee4f937251ae1A=5000
LIQUIDATION_BUY_DAILY_LIMITS=0xFC86A38E97F63852B49b61d44Eee4f937251ae1A=20000
LIQUIDATION_PRICE_PAIRS=0xFC86A38E97F63852B49b61d44Eee4f937251ae1A=USDCUSD,0xb16F35c0Ae2912430DAc15764477E179D9B9EbEa=ETHUSD
```
- `LIQUIDATION_BUY_LIMITS`: the most it pays for one position, in whole tokens.
- `LIQUIDATION_BUY_DAILY_LIMITS`: the most it pays in any 24 hours, over all positions. Purchases are recorded in the
  database before they are sent, at up to 2% above the quote, so a restart does not reset the total. **A new database
  does.**
- `LIQUIDATION_PRICE_PAIRS`: the [Kraken](https://docs.kraken.com/api/docs/rest-api/get-ticker-information) pair
  against USD for the base asset and for each token you are willing to buy (its ERC-20 address covers both versions).
  The service only sends a purchase when the most it can cost is no more than the holdings would sell for there at
  that moment, and never while Kraken does not answer. A
  token without a pair counts as worth nothing. Only the best bid is read, not how much it is for: list tokens with a
  deep market only.
- When a purchase is refused, it checks again every minute. That costs no gas while our one-hour freeze stands. When the
  pool sale would also leave the lender short, a lapsed freeze is only renewed once the purchase would go through, or
  when the lender-only time is over (at most a day), to try the pool again.
- Run one instance per database: the daily limit is not shared between processes that buy at the same moment.
- The wallet must hold the base asset, plus ETH for gas (keep at least 0.3 ETH, more when gas is expensive). When it
  has too little, the service sends nothing and logs "Low balance". The asset must support `approve` and
  `transferFrom`.
- The purchase and the closing `liquidate` go in one transaction. It approves the module for the quoted price plus
  2%, never more than a limit.
- **The bought tokens stay in the wallet and are not sold.** Their price can fall until you sell them.
- It buys a whole position or nothing, and not while the oracle reports the price feed as down or in disagreement with
  its second source.
- There is no minimum size: on a very small loan the gas can cost more than the 3% discount.

### Reporting price feeds that are down
Every minute the service checks the Chainlink feed of each token held in an open position. While one is down, it
reports that to the oracle (`poke`) every 5 minutes, which costs gas. The oracle needs these reports to switch to a
token's second source, and to let its owner replace a dead feed without the two-day wait.

## 2. Help commands
Check logs
```bash
docker compose -f docker-compose.yaml logs -f tracker
```
Drop db
```bash
docker compose -f docker-compose.yml down -v
```

## 3. Update Margin Module Address
If you want to update the Margin Module Address, you can do it by running the following next steps
Change the `MARGIN_MODULE_ADDRESS` in the `.env` file to the new address<br>
You should down old data in the database
```bash
docker compose -f docker-compose.yml down -v
```
And run command `1.3`

<br>
Added liquidation tracker draft by @kostya12362



