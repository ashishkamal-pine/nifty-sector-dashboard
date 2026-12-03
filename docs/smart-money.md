# Smart Money market map

Open the local dashboard at [Smart Money](http://localhost:8765/smart-money).

## Reference behavior

The VolumeLens board shows front-month index futures above a market map of F&O
stocks. Breadth uses the sign of the move from the previous close. The ranked
tiles use displacement, so their order can differ from a ranking by daily return.
The stock details can show the latest structure event, nearby zones and liquidity.

VolumeLens scales displacement by the mean daily high–low range over 50 sessions.
It counts a move when its excursion from the previous close is at least twice
the opposite excursion, or when price has crossed the previous close and sits in
the directional outer third of the session range. Other moves score zero.

Structure is based on a close past a swing confirmed by three candles on either
side. A break in the prior break direction is BOS. A reversal is CHoCH. Each swing
can break once. An order block uses the last opposing candle before the break,
skipping unusually wide candles, and remains until a close through it. A fair
value gap uses the non-overlapping range of the first and third candles in a
three-candle sequence. Liquidity sweeps wick through a prior-day or opening
15-minute extreme and close back inside. The reference also describes ask-side
share from classified trade flow.

Source: [VolumeLens Smart Money, in-page help](https://volumelens.com/smart-money).

## Local implementation

The local board polls NSE's F&O cash market watch every eight seconds while visible.
The timestamp comes from NSE. The chart spans 09:15 IST through the latest NSE snapshot, capped at 15:30 IST.
Yahoo five-minute cash-stock closes backfill the NSE quote session, and newer
NSE observations extend the trace. Returns use the NSE previous close. The server
keeps NSE observations in memory until restart or session rollover. Selecting a
ranked tile highlights its trace and shows quote details.

The server loads prior NSE daily security reports in the background for the
50-session range. Stocks without 50 observations have no displacement score.
Futures cards show the nearest non-expired contract when the corresponding NSE
feed responds. Unavailable contracts are labeled explicitly.

Pin a stock to see its latest BOS or CHoCH, order block, fair value gap and
liquidity sweeps calculated from completed Yahoo Finance five-minute OHLC bars.
PDH and PDL refer to prior session extremes. ORH and ORL refer to the opening
15-minute range. Candle signals are available for the pinned cash stock. Futures
cards show quotes, and Kotak Neo quotes carry a delay label and source timestamp.
Institutional activity and delivery remain available in the expandable panel.

The board now uses NSE MCP `cm_get_stock_quote` concurrently for the complete
bundled NSE universe. Yahoo Finance Spark supplies the five-minute history used
for traces and remains the fallback if MCP is unavailable for a symbol or the
whole request. The futures cards use NSE MCP for NIFTY and BANKNIFTY, with a
Yahoo SENSEX index proxy because SENSEX is not an NSE cash-market instrument.

The server connects to the free NSE Capital Market MCP server at
`https://mcp.nseindia.in/cmmkt/mcp`. `cm_get_live_gainers` and
`cm_get_live_losers` remain available for mover validation, while
`cm_get_live_indices` supplies NIFTY 50 and NIFTY BANK values. The page labels
the source as `NSE MCP` and shows the MCP update time. MCP is near-real-time
delayed and does not provide tick-by-tick order-book data, so Yahoo remains
necessary for broad history and candles.

The same source policy is used by the Performance Board and Rotation tabs:
current sector and constituent quotes prefer MCP, while Yahoo supplies the
historical windows needed for weekly/monthly comparisons and RRG tails. If MCP
is throttled or unavailable, those tabs fall back to their existing Yahoo
builders without blocking the dashboard.

Upstox documents an instrument master for NSE and BSE derivatives and an
authenticated intraday OHLC API. These are candidate sources for BANKNIFTY and
SENSEX futures and candle-based structure. The local app currently has no Upstox
connection.

[Upstox instruments](https://upstox.com/developer/api-documentation/instruments/)
· [Upstox intraday candles](https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data/)
Set UPSTOX_ACCESS_TOKEN in the environment that launches app.py to enable the
Upstox quote fallback. The dashboard resolves the nearest non-expired NSE or
BSE futures contract from the instrument master and requests the quote from
Upstox Full Market Quotes V3. The token stays on the server. Quotes with a
last trade date outside the stock board's NSE session are omitted.

[Upstox Full Market Quotes V3](https://upstox.com/developer/api-documentation/get-full-market-quote-v3/)
