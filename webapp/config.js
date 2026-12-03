// config.js - the networks, contracts and safety limits the web app uses.
//
// Plain-language summary:
//   * "Base Sepolia" is a TEST network. Its coins are free and worth nothing.
//     The app starts here so you can practise without risking money.
//   * "Base" is the REAL network (a cheap "layer 2" on top of Ethereum).
//     Trades there use real ETH and real USDC.
//   * Every trade goes through Uniswap v3, a decentralised exchange. The app
//     never holds your coins or your keys: MetaMask asks you to approve
//     every single transaction.
//
// Where the addresses come from (checked 2026-12-03):
//   Uniswap v3 contracts: https://developers.uniswap.org/docs/protocols/v3/deployments/v3-base-deployments
//                         cross-checked with https://docs.base.org/chain/contracts
//   USDC (issued by Circle): https://developers.circle.com/stablecoins/usdc-contract-addresses
// On top of that, the app reads each contract on the chain when it loads and
// refuses to trade if a token's symbol or decimals do not match (see app.js).

window.AUTOBOT_CONFIG = {
  // Which network is picked when the page first opens.
  defaultNetwork: "base-sepolia",

  networks: {
    "base-sepolia": {
      label: "Base Sepolia (TEST money)",
      isRealMoney: false,
      chainId: 84532,
      // Public RPC = a free public server the app reads prices and balances from.
      rpcUrl: "https://sepolia.base.org",
      explorer: "https://sepolia.basescan.org",
      nativeSymbol: "ETH",
      uniswap: {
        quoterV2: "0xC5290058841028F1614F3A6F0F5816cAd0df5E27",
        swapRouter02: "0x94cC0AaC535CCDB3C01d6787D6413C739ae12bc4",
      },
      weth: "0x4200000000000000000000000000000000000006",
      usdc: { address: "0x036CbD53842c5426634e7929541eC2318f3dCF7e", symbol: "USDC", decimals: 6 },
      // ETH kept back when you press "Max", so you can still pay the network fee.
      gasReserveEth: "0.0005",
      // No size limit on fake money.
      maxTradeUsd: null,
      // Where to get free test coins.
      faucets: [
        { name: "Free test ETH (Base docs list of faucets)", url: "https://docs.base.org/get-started/get-funds" },
        { name: "Test USDC faucet (Circle)", url: "https://faucet.circle.com/" },
      ],
    },

    base: {
      label: "Base (REAL money)",
      isRealMoney: true,
      chainId: 8453,
      rpcUrl: "https://mainnet.base.org",
      explorer: "https://basescan.org",
      nativeSymbol: "ETH",
      uniswap: {
        quoterV2: "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a",
        swapRouter02: "0x2626664c2603336E57B271c5C0b26F421741e481",
      },
      weth: "0x4200000000000000000000000000000000000006",
      usdc: { address: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", symbol: "USDC", decimals: 6 },
      gasReserveEth: "0.0003",
      // Safety cap: the app refuses a single trade worth more than this many
      // US dollars. Raise it here on purpose once you trust the app.
      maxTradeUsd: 200,
      faucets: [],
    },
  },

  // Uniswap v3 fee tiers to try, in "hundredths of a basis point":
  // 100 = 0.01%, 500 = 0.05%, 3000 = 0.30%, 10000 = 1.00%.
  // The app asks for a quote in every tier and uses the one that pays you most.
  feeTiers: [100, 500, 3000, 10000],

  // Slippage = how much worse than the quote you will accept before the
  // trade cancels itself. 50 = 0.50%.
  slippageChoicesBps: [10, 50, 100, 300],
  defaultSlippageBps: 50,

  // Price impact = how much your own trade moves the pool price.
  // Above "warn" the app shows a warning; above "block" it refuses the trade.
  priceImpactWarnBps: 100, // 1%
  priceImpactBlockBps: 1500, // 15%

  // A trade that is still not mined after this many minutes cancels itself.
  deadlineMinutes: 10,

  // Candles for the chart come from a public exchange price feed. They are a
  // REFERENCE only: your trade price comes from the Uniswap pool quote.
  chartPair: { coinbase: "ETH-USD", okx: "ETH-USDT" },
};
