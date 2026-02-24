# Import json so we can parse JSON strings returned by some API fields.
import json
# Import Decimal for exact money/probability math.
from decimal import Decimal, InvalidOperation
# Import requests for HTTP calls.
import requests

# Base URL for Polymarket market metadata.
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
# Base URL for Polymarket order books.
CLOB_BASE_URL = "https://clob.polymarket.com"
# Timeout for each HTTP request in seconds.
REQUEST_TIMEOUT_SECONDS = 20
# Number of markets to fetch per page.
MARKET_PAGE_SIZE = 100

# Volume filter: only scan markets with more than $100,000 volume.
MIN_VOLUME_USD = Decimal("100000")
# Buy-both threshold: YES ask + NO ask must be below 1.00.
BUY_BOTH_THRESHOLD = Decimal("1.00")
# Mint-and-sell threshold: YES bid + NO bid must be above 1.00.
MINT_SELL_THRESHOLD = Decimal("1.00")

# Width for the first table column.
MARKET_NAME_WIDTH = 58


# Convert unknown values into Decimal safely.
def to_decimal(value, default=Decimal("0")):
    # Return fallback if value is missing.
    if value is None:
        # Use the provided default.
        return default
    # Try Decimal conversion.
    try:
        # Convert via string to support ints, floats, and strings consistently.
        return Decimal(str(value))
    # Handle invalid numeric values.
    except (InvalidOperation, TypeError):
        # Return fallback when parsing fails.
        return default


# Convert list-like API fields that may arrive as raw JSON strings.
def to_list(value):
    # Return as-is when already a list.
    if isinstance(value, list):
        # Keep original list.
        return value
    # Parse when field is a JSON string.
    if isinstance(value, str):
        # Wrap JSON parsing so malformed values do not crash the script.
        try:
            # Parse into Python object.
            parsed_value = json.loads(value)
            # Return only if parsed object is a list.
            if isinstance(parsed_value, list):
                # Use parsed list.
                return parsed_value
        # Ignore malformed JSON and fall through.
        except json.JSONDecodeError:
            # No-op; fallback happens below.
            pass
    # Return empty list for unsupported values.
    return []


# Fetch all active/open markets from Gamma with offset pagination.
def fetch_all_active_markets():
    # Accumulate pages here.
    all_markets = []
    # Start from first page.
    offset = 0
    # Keep requesting until last page.
    while True:
        # Query for one page.
        params = {
            "active": "true",
            "closed": "false",
            "limit": MARKET_PAGE_SIZE,
            "offset": offset,
        }
        # Call the Gamma markets endpoint.
        response = requests.get(
            f"{GAMMA_BASE_URL}/markets",
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        # Raise on non-2xx responses.
        response.raise_for_status()
        # Decode JSON payload.
        page = response.json()
        # Validate payload type.
        if not isinstance(page, list):
            # Stop with clear message on format mismatch.
            raise ValueError("Gamma /markets response was not a list.")
        # Stop when no more rows are returned.
        if not page:
            # End pagination.
            break
        # Append current page rows.
        all_markets.extend(page)
        # Stop if this page is smaller than full page size.
        if len(page) < MARKET_PAGE_SIZE:
            # Last page reached.
            break
        # Move to next page.
        offset += MARKET_PAGE_SIZE
    # Return all fetched markets.
    return all_markets


# Extract a numeric market volume from known field names.
def extract_market_volume(market):
    # Check common volume keys seen in Gamma payloads.
    for key in ("volume", "volumeNum", "volumeUsd", "volumeUSD"):
        # Parse and return first matching key.
        if key in market:
            # Convert field to Decimal.
            return to_decimal(market.get(key), default=Decimal("0"))
    # Fallback when no volume field exists.
    return Decimal("0")


# Return YES/NO token IDs only for strict binary YES/NO markets.
def extract_yes_no_token_ids(market):
    # Read outcomes (may be JSON string).
    outcomes = to_list(market.get("outcomes", []))
    # Read token IDs (may be JSON string).
    token_ids = to_list(market.get("clobTokenIds", []))
    # Binary-only rule: market must have exactly two outcomes and two token IDs.
    if len(outcomes) != 2 or len(token_ids) != 2:
        # Skip categorical/scalar/malformed markets.
        return None
    # Normalize both outcome labels.
    normalized_outcomes = [str(outcome).strip().upper() for outcome in outcomes]
    # Binary-only rule: labels must be exactly YES and NO.
    if set(normalized_outcomes) != {"YES", "NO"}:
        # Skip two-option markets that are not YES/NO.
        return None
    # Find the YES position.
    yes_index = normalized_outcomes.index("YES")
    # Find the NO position.
    no_index = normalized_outcomes.index("NO")
    # Return matching token IDs.
    return str(token_ids[yes_index]), str(token_ids[no_index])


# Build scan-ready rows after applying volume + binary filters.
def build_scan_inputs(markets):
    # Store markets that pass all filters.
    scan_markets = []
    # Loop through every fetched market.
    for market in markets:
        # Read condition ID for traceability.
        condition_id = market.get("conditionId") or market.get("condition_id")
        # Skip records with missing condition ID.
        if not condition_id:
            # Continue to next market.
            continue
        # Skip records marked as non-orderbook markets.
        if market.get("enableOrderBook") is False:
            # Continue to next market.
            continue
        # Parse market volume for liquidity filtering.
        market_volume = extract_market_volume(market)
        # Volume filter: keep only markets with volume > $100,000.
        if market_volume <= MIN_VOLUME_USD:
            # Ignore thinly traded markets.
            continue
        # Extract YES and NO token IDs with strict binary validation.
        token_pair = extract_yes_no_token_ids(market)
        # Skip non-binary markets.
        if token_pair is None:
            # Continue to next market.
            continue
        # Unpack validated token IDs.
        yes_token_id, no_token_id = token_pair
        # Store a normalized row for the scanner.
        scan_markets.append(
            {
                "condition_id": str(condition_id),
                "market_name": str(market.get("question") or "(No market name)"),
                "yes_token_id": yes_token_id,
                "no_token_id": no_token_id,
                "volume": market_volume,
            }
        )
    # Return filtered scan rows.
    return scan_markets


# Parse orderbook levels and return best price for one side.
def extract_best_from_levels(levels, side):
    # Ensure the levels object is list-like and not empty.
    if not isinstance(levels, list) or not levels:
        # No liquidity on this side.
        return None
    # Collect parsed prices from all valid levels.
    parsed_prices = []
    # Iterate each level entry.
    for level in levels:
        # Parse dict-form rows like {"price": "...", "size": "..."}.
        if isinstance(level, dict):
            # Convert dict price to Decimal.
            parsed_price = to_decimal(level.get("price"), default=None)
            # Keep valid prices only.
            if parsed_price is not None:
                # Add parsed price.
                parsed_prices.append(parsed_price)
        # Parse list/tuple-form rows like ["0.54", "100"].
        elif isinstance(level, (list, tuple)) and level:
            # Convert first element to Decimal as price.
            parsed_price = to_decimal(level[0], default=None)
            # Keep valid prices only.
            if parsed_price is not None:
                # Add parsed price.
                parsed_prices.append(parsed_price)
    # Return None if no valid prices were parsed.
    if not parsed_prices:
        # Nothing to compare.
        return None
    # Return highest price for bids.
    if side == "bid":
        # Best bid is max bid.
        return max(parsed_prices)
    # Return lowest price for asks.
    # Best ask is min ask.
    return min(parsed_prices)


# Read best bid from orderbook payload.
def extract_best_bid_from_book(book_payload):
    # Try common direct field names first.
    for key in ("best_bid", "bestBid", "bid"):
        # Parse direct field if present.
        if key in book_payload:
            # Convert direct field to Decimal.
            parsed = to_decimal(book_payload.get(key), default=None)
            # Return when conversion worked.
            if parsed is not None:
                # Direct best bid found.
                return parsed
    # Fallback to bids ladder parsing.
    return extract_best_from_levels(book_payload.get("bids"), side="bid")


# Read best ask from orderbook payload.
def extract_best_ask_from_book(book_payload):
    # Try common direct field names first.
    for key in ("best_ask", "bestAsk", "ask"):
        # Parse direct field if present.
        if key in book_payload:
            # Convert direct field to Decimal.
            parsed = to_decimal(book_payload.get(key), default=None)
            # Return when conversion worked.
            if parsed is not None:
                # Direct best ask found.
                return parsed
    # Fallback to asks ladder parsing.
    return extract_best_from_levels(book_payload.get("asks"), side="ask")


# Fetch one token's orderbook payload.
def fetch_book_for_token(token_id):
    # Query token order book.
    response = requests.get(
        f"{CLOB_BASE_URL}/book",
        params={"token_id": token_id},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    # Raise on non-2xx responses.
    response.raise_for_status()
    # Decode JSON payload.
    payload = response.json()
    # Validate expected object type.
    if not isinstance(payload, dict):
        # Stop with explicit message on shape mismatch.
        raise ValueError("CLOB /book response was not a dictionary.")
    # Return parsed payload.
    return payload


# Fetch best bid and best ask for all token IDs.
def fetch_best_book_prices(token_ids):
    # Store token -> {best_bid, best_ask}.
    token_prices = {}
    # De-duplicate token list while preserving order.
    seen = set()
    # Process tokens sequentially.
    for token_id in token_ids:
        # Skip duplicates to avoid redundant API calls.
        if token_id in seen:
            # Continue to next token.
            continue
        # Mark token as seen.
        seen.add(token_id)
        # Fetch token orderbook payload.
        book_payload = fetch_book_for_token(token_id)
        # Parse best bid from payload.
        best_bid = extract_best_bid_from_book(book_payload)
        # Parse best ask from payload.
        best_ask = extract_best_ask_from_book(book_payload)
        # Save both values for downstream arbitrage checks.
        token_prices[token_id] = {"best_bid": best_bid, "best_ask": best_ask}
    # Return all token prices.
    return token_prices


# Find both arbitrage types in one scan.
def find_arbitrage_opportunities():
    # Fetch all active markets.
    all_markets = fetch_all_active_markets()
    # Apply volume filter and strict binary filter.
    scan_markets = build_scan_inputs(all_markets)
    # Build flat token list for orderbook requests.
    token_ids = []
    # Add YES and NO token IDs for each kept market.
    for market in scan_markets:
        # Add YES token ID.
        token_ids.append(market["yes_token_id"])
        # Add NO token ID.
        token_ids.append(market["no_token_id"])
    # Fetch both bid and ask prices for all relevant tokens.
    token_prices = fetch_best_book_prices(token_ids)
    # Collect buy-both opportunities (ask sum < 1.00).
    buy_both_rows = []
    # Collect mint-and-sell opportunities (bid sum > 1.00).
    mint_sell_rows = []
    # Evaluate each filtered market.
    for market in scan_markets:
        # Read YES token prices.
        yes_prices = token_prices.get(market["yes_token_id"], {})
        # Read NO token prices.
        no_prices = token_prices.get(market["no_token_id"], {})
        # Pull YES best ask.
        yes_ask = yes_prices.get("best_ask")
        # Pull NO best ask.
        no_ask = no_prices.get("best_ask")
        # Pull YES best bid.
        yes_bid = yes_prices.get("best_bid")
        # Pull NO best bid.
        no_bid = no_prices.get("best_bid")
        # Check buy-both setup when both asks exist.
        if yes_ask is not None and no_ask is not None:
            # Compute total cost to buy both outcomes.
            total_cost = yes_ask + no_ask
            # Record only true buy-both arbitrage.
            if total_cost < BUY_BOTH_THRESHOLD:
                # Add one buy-both row.
                buy_both_rows.append(
                    {
                        "market_name": market["market_name"],
                        "yes_ask": yes_ask,
                        "no_ask": no_ask,
                        "total_cost": total_cost,
                    }
                )
        # Check mint-and-sell setup when both bids exist.
        if yes_bid is not None and no_bid is not None:
            # Compute total proceeds for selling both outcomes.
            total_bids = yes_bid + no_bid
            # Record only true mint-and-sell arbitrage.
            if total_bids > MINT_SELL_THRESHOLD:
                # Add one mint-and-sell row.
                mint_sell_rows.append(
                    {
                        "market_name": market["market_name"],
                        "yes_bid": yes_bid,
                        "no_bid": no_bid,
                        "total_bids": total_bids,
                    }
                )
    # Sort buy-both by cheapest total first.
    buy_both_rows.sort(key=lambda row: row["total_cost"])
    # Sort mint-and-sell by highest total first.
    mint_sell_rows.sort(key=lambda row: row["total_bids"], reverse=True)
    # Return summary and both arbitrage lists.
    return {
        "all_market_count": len(all_markets),
        "high_volume_binary_count": len(scan_markets),
        "buy_both_rows": buy_both_rows,
        "mint_sell_rows": mint_sell_rows,
    }


# Truncate long market names so table layout stays aligned.
def truncate_text(text, max_width):
    # Return unchanged when text fits.
    if len(text) <= max_width:
        # Keep original text.
        return text
    # Return shortened text with ellipsis.
    return text[: max_width - 3] + "..."


# Format a Decimal for price display.
def fmt_price(value):
    # Use fixed precision for cleaner visual comparison.
    return f"{value:.4f}"


# Print a clean fixed-width table in the terminal.
def print_opportunity_table(rows, headers, yes_key, no_key, total_key):
    # Build divider using the exact column widths.
    divider = (
        "+"
        + "-" * (MARKET_NAME_WIDTH + 2)
        + "+"
        + "-" * 12
        + "+"
        + "-" * 12
        + "+"
        + "-" * 12
        + "+"
    )
    # Print top border.
    print(divider)
    # Print column names.
    print(
        f"| {headers[0]:<{MARKET_NAME_WIDTH}} | "
        f"{headers[1]:>10} | "
        f"{headers[2]:>10} | "
        f"{headers[3]:>10} |"
    )
    # Print header separator.
    print(divider)
    # Print one formatted row per opportunity.
    for row in rows:
        # Keep first column width stable.
        market_name = truncate_text(row["market_name"], MARKET_NAME_WIDTH)
        # Convert YES value to aligned string.
        yes_value = fmt_price(row[yes_key])
        # Convert NO value to aligned string.
        no_value = fmt_price(row[no_key])
        # Convert total value to aligned string.
        total_value = fmt_price(row[total_key])
        # Print final row.
        print(
            f"| {market_name:<{MARKET_NAME_WIDTH}} | "
            f"{yes_value:>10} | "
            f"{no_value:>10} | "
            f"{total_value:>10} |"
        )
    # Print bottom border.
    print(divider)


# Print summary and both arbitrage sections.
def print_report(scan_result):
    # Extract summary counts.
    all_market_count = scan_result["all_market_count"]
    # Extract filtered market count.
    high_volume_binary_count = scan_result["high_volume_binary_count"]
    # Extract buy-both results.
    buy_both_rows = scan_result["buy_both_rows"]
    # Extract mint-and-sell results.
    mint_sell_rows = scan_result["mint_sell_rows"]
    # Print basic run stats.
    print(f"Active markets fetched: {all_market_count}")
    # Print count after strict filters.
    print(
        "High-volume strict binary markets scanned (> $100,000 volume): "
        f"{high_volume_binary_count}"
    )
    # Print buy-both result count.
    print(f"Buy-Both rows (YES ask + NO ask < 1.00): {len(buy_both_rows)}")
    # Print mint-and-sell result count.
    print(f"Mint-and-Sell rows (YES bid + NO bid > 1.00): {len(mint_sell_rows)}")
    # Render buy-both section.
    print()
    # Print buy-both section title.
    print("Buy-Both Arbitrage (Best Asks)")
    # Handle empty buy-both list.
    if not buy_both_rows:
        # Print clean no-op message.
        print("No buy-both arbitrage opportunities found.")
    else:
        # Print alert when section has opportunities.
        print("🚨 Arbitrage Opportunity Found! 🚨")
        # Print buy-both table.
        print_opportunity_table(
            rows=buy_both_rows,
            headers=("Market Name", "YES Ask", "NO Ask", "Total"),
            yes_key="yes_ask",
            no_key="no_ask",
            total_key="total_cost",
        )
    # Render mint-and-sell section.
    print()
    # Print mint-and-sell section title.
    print("Mint-and-Sell Arbitrage (Best Bids)")
    # Handle empty mint-and-sell list.
    if not mint_sell_rows:
        # Print clean no-op message.
        print("No mint-and-sell arbitrage opportunities found.")
    else:
        # Print alert when section has opportunities.
        print("🚨 Arbitrage Opportunity Found! 🚨")
        # Print mint-and-sell table.
        print_opportunity_table(
            rows=mint_sell_rows,
            headers=("Market Name", "YES Bid", "NO Bid", "Total"),
            yes_key="yes_bid",
            no_key="no_bid",
            total_key="total_bids",
        )


# Main script workflow.
def main():
    # Print startup line.
    print("Scanning strict binary high-volume Polymarket markets for both arbitrage types...")
    # Run scanner logic.
    scan_result = find_arbitrage_opportunities()
    # Render report.
    print_report(scan_result)


# Run only when executed directly.
if __name__ == "__main__":
    # Catch network and HTTP failures.
    try:
        # Execute main function.
        main()
    # Handle request-related errors.
    except requests.RequestException as error:
        # Print network/API error details.
        print(f"Network or API error: {error}")
    # Handle payload validation and parse errors.
    except ValueError as error:
        # Print parsing error details.
        print(f"Data parsing error: {error}")
