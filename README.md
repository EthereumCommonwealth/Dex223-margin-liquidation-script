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
```
`SWEEP_EVERY_BLOCKS`: check every open position each this many blocks (0 disables). Prices also move with no
pool event, so this is what notices a Chainlink update. One RPC call per open position.

`LIQUIDATION_BUY_LIMITS`: see "Buying the holdings" below. Empty means the service never buys.

### 1.3. Build docker image and run the container
```bash
docker compose -f docker-compose.yml --build up -d
```


### Buying the holdings
A liquidation sells the position's holdings into the Dex223 pool, for at least 95% of the oracle's price. When the
pool is too shallow or its price is off, that sale reverts and the loan stays open. The margin module with
`liquidateBuy` then lets the liquidator buy the holdings itself at 97% of the liquidation price.

The service does this only for base assets listed in `LIQUIDATION_BUY_LIMITS`, as
`<base asset address>=<whole tokens>`, comma separated:
```env
LIQUIDATION_BUY_LIMITS=0xFC86A38E97F63852B49b61d44Eee4f937251ae1A=5000
```
- The number is the most it pays for one position. The wallet's balance limits the total.
- The wallet must hold that base asset, plus ETH for gas. The asset must support `approve` and `transferFrom`.
- The purchase and the closing `liquidate` go in one transaction. It approves the module for the quoted price plus
  2%, never more than the limit.
- **The bought tokens stay in the wallet and are not sold.** Their price can fall until you sell them.
- It buys a whole position or nothing.
- It does not buy while the oracle reports the price feed as down, or in disagreement with its second source. A token
  with no second source gets no such check: if its feed is wrong, the service pays the wrong price.
- **There is no total limit over time.** A feed that lags a falling market lets someone open many loans and have the
  service buy each one above the market price, until the wallet is empty. Keep in the wallet only what you accept
  losing, and leave this off on mainnet until a total limit and a second price check are in place.
- There is no minimum size: on a very small loan the gas can cost more than the 3% discount.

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



