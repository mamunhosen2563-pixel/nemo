"""Product matching algorithm for Nemo: loads products.csv and predicts matching products."""

import csv
import difflib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger("nemo_forwarder")

STOP_WORDS = {
    "предложите",
    "привет",
    "здравствуйте",
    "экшн",
    "камера",
    "куплю",
    "нужен",
    "нужна",
    "нужно",
    "срочно",
    "новый",
    "новая",
    "новое",
    "new",
    "sealed",
    "в",
    "на",
    "и",
    "с",
    "for",
    "with",
    "no",
    "without",
    "без",
    "kit",
}

VARIANT_WORDS = {
    "combo",
    "creator",
    "standard",
    "pro",
    "mini",
    "ultra",
    "max",
    "plus",
    "air",
    "lite",
    "fly",
    "more",
    "adventure",
    "essential",
    "action",
    "pocket",
    "mic",
    "osmo",
    "rs",
    "ronin",
    "inreach",
    "solar",
    "amoled",
    "sapphire",
}

SERIES_TIER_WORDS = {
    "pro",
    "crossover",
    "e",
    "jr",
    "mini",
    "ultra",
    "max",
    "plus",
    "air",
    "lite",
    "ii",
    "iii",
    "iv",
    "m2",
    "m3",
    "m4",
    "m5",
}

CONFIG_WORDS = {
    "standard",
    "adventure",
    "essential",
    "creator",
    "tracking",
    "advanced",
    "solar",
    "amoled",
    "transmitter",
    "receiver",
    "rx",
    "1rx",
    "2rx",
    "case",
}

KNOWN_BRANDS = {
    "dji",
    "gopro",
    "garmin",
    "insta",
    "insta360",
    "hollyland",
    "rode",
    "sony",
    "canon",
    "nikon",
}

FAMILY_WORDS = {
    "fenix",
    "instinct",
    "insticnt",
    "enduro",
    "forerunner",
    "venu",
    "descent",
    "vivoactive",
    "vivofit",
    "approach",
    "montana",
    "gpsmap",
    "edge",
    "varia",
    "hrm",
    "dash",
    "index",
    "xero",
    "cirqa",
    "lily",
    "tactix",
    "etrex",
    "pocket",
    "action",
    "mobile",
    "nano",
    "mic",
    "mavic",
    "hero",
    "ronin",
    "rs",
    "luna",
    "ace",
    "go",
    "link",
    "flow",
}

COLOR_WORDS = {
    "black",
    "white",
    "silver",
    "gray",
    "grey",
    "gold",
    "orange",
    "blue",
    "green",
    "pink",
    "red",
    "lavender",
    "citron",
    "graphite",
    "slate",
    "whitestone",
    "autumn",
    "spark",
    "walnut",
    "olive",
    "fog",
    "french",
    "mauve",
    "orchid",
    "navy",
    "mango",
    "jasper",
    "charcoal",
    "pebble",
    "cream",
    "chestnut",
}

TOKEN_SYNONYMS = {
    "мм": "mm",
    "ii": "m2",
    "iii": "m3",
    "iv": "m4",
    "standart": "standard",
    "essentials": "essential",
    "solor": "solar",
    "черный": "black",
    "черные": "black",
    "черная": "black",
    "чёрный": "black",
    "чёрные": "black",
    "белый": "white",
    "белые": "white",
    "серебристый": "silver",
    "серый": "gray",
    "золотой": "gold",
    "синий": "blue",
    "зеленый": "green",
    "зелёный": "green",
    "розовый": "pink",
    "оранжевый": "orange",
}

TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}\s*(?:am|pm)?\b", re.IGNORECASE)
LIST_PREFIX_RE = re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE)
QUANTITY_RE = re.compile(r"\b\d+\s*(?:шт|pcs?|pieces?)\.?", re.IGNORECASE)
TRAILING_QTY_RE = re.compile(r"(?:\s+-\s+|\s{2,})\d+\s*$")
_QTY_ANCHOR_WORDS = "|".join(
    sorted(
        COLOR_WORDS
        | CONFIG_WORDS
        | {"combo", "edition", "band", "case", "strap", "bezel", "titanium", "silicone", "leather", "body", "kit"}
    )
)
TRAILING_DESC_QTY_RE = re.compile(rf"\b({_QTY_ANCHOR_WORDS})\s+\d+\s*$", re.IGNORECASE)
PART_CODE_RE = re.compile(r"\b\d{3}-\d{5}-\d{2}\b")
GOPRO_SKU_RE = re.compile(r"\bchd[a-z]{2}-\d{3}-[a-z]{2}\b", re.IGNORECASE)
MARK_ROMAN_RE = re.compile(r"\b(?:mark|mk|gen)\s*(ii|iii|iv|v|\d+)\b", re.IGNORECASE)
NEGATION_RE = re.compile(r"\b(?:no|without|без)\s+([a-zа-яё0-9]+)\b", re.IGNORECASE)
CHANNEL_SPACE_RE = re.compile(r"\b(\d+)\s+(tx|rx)\b", re.IGNORECASE)
MOBILE_RX_RE = re.compile(r"\b(\d+)\s+mobile\s+rx\b", re.IGNORECASE)
GO_PRO_SPACE_RE = re.compile(r"\bgo\s+pro\b", re.IGNORECASE)
OSMO_5_SHORTHAND_RE = re.compile(r"\bosmo\s+5\b(?!\s*pro)", re.IGNORECASE)
ACTION_5_SHORTHAND_RE = re.compile(r"\baction\s+5\b(?!\s*pro)", re.IGNORECASE)
DJI_5_PRO_RE = re.compile(r"\bdji\s+5\s+pro\b", re.IGNORECASE)
ADVANCED_TYPO_RE = re.compile(r"\badvanced\b(?!\s+tracking)", re.IGNORECASE)
TRANSMITTER_COUNT_RE = re.compile(r"\btransmitter\s+(\d+)\b", re.IGNORECASE)
PRO_SUFFIX_RE = re.compile(r"\b(\d+)p\b", re.IGNORECASE)
ATTACHED_MARK_RE = re.compile(r"(?<=\d)(m[2-5])\b", re.IGNORECASE)
ATTACHED_SERIES_RE = re.compile(r"(?<=[a-z])(\d+(?:tx|rx|s))\b", re.IGNORECASE)
TOKEN_SPLIT_RE = re.compile(r"\d+(?:-\d+)+|[a-zа-яё0-9]+", re.IGNORECASE)
ALPHA_NUM_SPLIT_RE = re.compile(r"(?<=\d)(?=[a-zа-яё])|(?<=[a-zа-яё])(?=\d)", re.IGNORECASE)
KEEP_WHOLE_MODEL_RE = re.compile(
    r"^(?:\d+(?:tx|rx|s)|m[2-5]|x1|g2|mk3i|s2|c2|s12)$", re.IGNORECASE
)

ROMAN_TO_DIGIT = {"ii": "2", "iii": "3", "iv": "4", "v": "5"}


def _normalize_mark(match: re.Match[str]) -> str:
    gen = match.group(1).lower()
    return f"m{ROMAN_TO_DIGIT.get(gen, gen)}"


def extract_negated_tokens(text: str) -> Tuple[str, Set[str]]:
    """Extract negated features like 'No inReach' and remove them from the positive text."""
    negated: Set[str] = set()

    def _collect(match: re.Match[str]) -> str:
        word = match.group(1).lower()
        negated.add(TOKEN_SYNONYMS.get(word, word))
        return " "

    cleaned = NEGATION_RE.sub(_collect, text)
    return cleaned, negated


def tokenize_product_text(text: str) -> List[str]:
    """Normalize and tokenize product text, keeping channel/series codes and part numbers intact."""
    cleaned = LIST_PREFIX_RE.sub("", text)
    cleaned = GOPRO_SKU_RE.sub(" ", cleaned)
    cleaned = TRANSMITTER_COUNT_RE.sub(r"\1tx", cleaned)
    cleaned = TRAILING_QTY_RE.sub("", cleaned)
    cleaned = TRAILING_DESC_QTY_RE.sub(r"\1", cleaned)
    cleaned = QUANTITY_RE.sub(" ", cleaned)
    cleaned = TIMESTAMP_RE.sub(" ", cleaned.lower())
    cleaned = GO_PRO_SPACE_RE.sub("gopro", cleaned)
    cleaned = OSMO_5_SHORTHAND_RE.sub("osmo action 5 pro", cleaned)
    cleaned = ACTION_5_SHORTHAND_RE.sub("action 5 pro", cleaned)
    cleaned = DJI_5_PRO_RE.sub("dji osmo action 5 pro", cleaned)
    cleaned = ADVANCED_TYPO_RE.sub("adventure", cleaned)
    cleaned = MARK_ROMAN_RE.sub(_normalize_mark, cleaned)
    cleaned = ATTACHED_MARK_RE.sub(r" \1", cleaned)
    cleaned = ATTACHED_SERIES_RE.sub(r" \1", cleaned)
    cleaned = PRO_SUFFIX_RE.sub(r"\1 pro", cleaned)
    cleaned = MOBILE_RX_RE.sub(r"\1rx mobile", cleaned)
    normalized = CHANNEL_SPACE_RE.sub(r"\1\2", cleaned)
    tokens: List[str] = []
    for raw in TOKEN_SPLIT_RE.findall(normalized):
        raw = TOKEN_SYNONYMS.get(raw, raw)
        if raw in STOP_WORDS:
            continue
        if KEEP_WHOLE_MODEL_RE.match(raw):
            tokens.append(raw)
            continue
        parts = ALPHA_NUM_SPLIT_RE.split(raw)
        if len(parts) > 1:
            tokens.extend(TOKEN_SYNONYMS.get(p, p) for p in parts if p)
        else:
            tokens.append(raw)
    if "2rx" in tokens and "1tx" in tokens:
        swap = {"2rx": "2tx", "1tx": "1rx"}
        tokens = [swap.get(t, t) for t in tokens]
    if "mark" in tokens or "mk" in tokens:
        for idx, tok in enumerate(tokens):
            if tok in {"2", "3", "4", "5"}:
                tokens[idx] = f"m{tok}"
                tokens = [t for t in tokens if t not in {"mark", "mk"}]
                break
    return tokens


def is_number_token(token: str) -> bool:
    return any(ch.isdigit() for ch in token)


def is_model_or_variant_token(token: str) -> bool:
    return is_number_token(token) or token in VARIANT_WORDS


def parse_in_stock(value: Optional[str]) -> bool:
    if value is None:
        return True
    cleaned = value.strip().lower()
    if not cleaned:
        return True
    return cleaned not in {"0", "false", "no", "n", "out", "out of stock", "нет"}


def fuzzy_token_match(token: str, candidate_tokens: frozenset[str]) -> Optional[str]:
    """Return a close alphabetic token from candidate_tokens (e.g. standart -> standard), or None."""
    if len(token) < 4 or is_number_token(token):
        return None
    best_match: Optional[str] = None
    best_ratio = 0.80
    for cand in candidate_tokens:
        if len(cand) < 4 or is_number_token(cand):
            continue
        ratio = difflib.SequenceMatcher(None, token, cand).ratio()
        if ratio >= best_ratio:
            best_ratio = ratio
            best_match = cand
    return best_match


@dataclass(frozen=True)
class ProductEntry:
    name: str
    price: str
    in_stock: bool
    norm_text: str
    tokens: frozenset[str]
    key_tokens: frozenset[str]
    color_tokens: frozenset[str]
    config_tokens: frozenset[str]
    part_codes: frozenset[str]
    code: str = ""


def extract_case_colors(name: str, color_tokens: frozenset[str]) -> frozenset[str]:
    """For watches that specify a '... Case and ... Band', return only the case/bezel colors."""
    case_band_match = re.search(r"\bcase\b.*\band\b.*\bband\b", name, re.IGNORECASE)
    if not case_band_match:
        return color_tokens
    prefix = re.split(r"\band\b", name, maxsplit=1, flags=re.IGNORECASE)[0]
    prefix_colors = frozenset(t for t in tokenize_product_text(prefix) if t in COLOR_WORDS)
    return prefix_colors or color_tokens


class ProductMatcher:
    """Builds an in-memory map of products.csv and auto-rebuilds when the file changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: Optional[float] = None
        self._products: List[ProductEntry] = []
        self._brand_index: Dict[str, List[ProductEntry]] = {}
        self._code_index: Dict[str, List[ProductEntry]] = {}
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        if not self.path.exists():
            if self._mtime is not None:
                self._mtime = None
                self._products = []
                self._brand_index = {}
                self._code_index = {}
                logger.warning("products.csv not found; product matching disabled.")
            return

        mtime = self.path.stat().st_mtime
        if mtime == self._mtime:
            return

        self._mtime = mtime
        products: List[ProductEntry] = []
        brand_index: Dict[str, List[ProductEntry]] = {}
        code_index: Dict[str, List[ProductEntry]] = {}

        with self.path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                self._products = []
                self._brand_index = {}
                return

            fields = {f.strip().lower(): f for f in reader.fieldnames if f}
            name_col = (
                fields.get("name")
                or fields.get("product")
                or fields.get("products")
                or fields.get("product_name")
                or fields.get("products name")
                or fields.get("product name")
                or fields.get("title")
            )
            price_col = fields.get("price")
            stock_col = fields.get("stock") or fields.get("in_stock") or fields.get("status")
            code_col = (
                fields.get("code")
                or fields.get("sku")
                or fields.get("part_number")
                or fields.get("article")
                or fields.get("products code")
                or fields.get("product code")
            )

            if not name_col or not price_col:
                logger.warning("products.csv must have 'name' and 'price' columns.")
                self._products = []
                self._brand_index = {}
                self._code_index = {}
                return

            for row in reader:
                name = (row.get(name_col) or "").strip()
                price = (row.get(price_col) or "").strip()
                if not name or name.startswith("#"):
                    continue
                in_stock = parse_in_stock(row.get(stock_col)) if stock_col else True
                code_raw = (row.get(code_col) or "").strip() if code_col else ""
                part_codes = frozenset(
                    PART_CODE_RE.findall(f"{name} {code_raw}")
                )
                tokens = tokenize_product_text(name)
                if not tokens:
                    continue
                token_set = frozenset(tokens)
                key_tokens = frozenset(t for t in token_set if is_model_or_variant_token(t))
                color_tokens = extract_case_colors(
                    name, frozenset(t for t in token_set if t in COLOR_WORDS)
                )
                config_tokens = frozenset(t for t in token_set if t in CONFIG_WORDS)
                entry = ProductEntry(
                    name=name,
                    price=price,
                    in_stock=in_stock,
                    norm_text=" ".join(tokens),
                    tokens=token_set,
                    key_tokens=key_tokens,
                    color_tokens=color_tokens,
                    config_tokens=config_tokens,
                    part_codes=part_codes,
                    code=code_raw,
                )
                products.append(entry)
                for tok in token_set:
                    brand_index.setdefault(tok, []).append(entry)
                for code in part_codes:
                    code_index.setdefault(code, []).append(entry)

        self._products = products
        self._brand_index = brand_index
        self._code_index = code_index
        logger.info("Loaded %d product(s) from products.csv", len(products))

    def _match_single(
        self, text: str, matched_brand: Optional[str] = None, threshold: float = 0.65
    ) -> List[Tuple[float, ProductEntry]]:
        """Match a single line or block of text against products.csv."""
        positive_text, negated_tokens = extract_negated_tokens(text)
        msg_codes = frozenset(PART_CODE_RE.findall(positive_text))
        if msg_codes:
            exact_code_hits: List[Tuple[float, ProductEntry]] = []
            seen_code_ids: Set[int] = set()
            for code in msg_codes:
                for entry in self._code_index.get(code, []):
                    if id(entry) not in seen_code_ids:
                        seen_code_ids.add(id(entry))
                        exact_code_hits.append((1.0, entry))
            if exact_code_hits:
                return exact_code_hits

        msg_tokens_list = tokenize_product_text(positive_text)
        msg_tokens = frozenset(msg_tokens_list)
        if len(msg_tokens) < 2:
            return []

        msg_key_tokens = frozenset(t for t in msg_tokens if is_model_or_variant_token(t))
        msg_num_tokens = frozenset(t for t in msg_tokens if is_number_token(t))
        msg_color_tokens = frozenset(t for t in msg_tokens if t in COLOR_WORDS)
        msg_config_tokens = frozenset(t for t in msg_tokens if t in CONFIG_WORDS)
        msg_tier_tokens = frozenset(t for t in msg_tokens if t in SERIES_TIER_WORDS)
        msg_family_tokens = frozenset(t for t in msg_tokens if t in FAMILY_WORDS)

        candidates = self._products
        line_brands = msg_tokens & KNOWN_BRANDS
        if line_brands:
            indexed_list: List[ProductEntry] = []
            seen_ids: Set[int] = set()
            for b in line_brands:
                for entry in self._brand_index.get(b, []):
                    if id(entry) not in seen_ids:
                        seen_ids.add(id(entry))
                        indexed_list.append(entry)
            if indexed_list:
                candidates = indexed_list
        elif matched_brand:
            brand_key = matched_brand.strip().lower()
            indexed = self._brand_index.get(brand_key)
            if indexed:
                candidates = indexed
        elif not msg_family_tokens:
            return []

        scored: List[Tuple[float, ProductEntry]] = []
        fallback_candidates: List[Tuple[float, ProductEntry]] = []
        msg_total_weight = sum(2.0 if t in msg_key_tokens else 1.0 for t in msg_tokens)

        for entry in candidates:
            exact_overlap = entry.tokens & msg_tokens
            matched_csv_tokens = set(exact_overlap)
            fuzzy_msg_tokens: Set[str] = set()

            for t in msg_tokens - exact_overlap:
                matched_cand = fuzzy_token_match(t, entry.tokens)
                if matched_cand:
                    fuzzy_msg_tokens.add(t)
                    matched_csv_tokens.add(matched_cand)

            if not matched_csv_tokens:
                continue

            # How much of the incoming message is covered by this CSV product
            msg_matched_weight = 0.0
            for t in exact_overlap:
                msg_matched_weight += 2.0 if t in msg_key_tokens else 1.0
            for t in fuzzy_msg_tokens:
                msg_matched_weight += 0.9 * (2.0 if t in msg_key_tokens else 1.0)
            msg_coverage = msg_matched_weight / msg_total_weight if msg_total_weight else 0.0

            # How much of the CSV product is covered by the message (used in Step 2 fallback)
            csv_total_weight = sum(2.0 if t in entry.key_tokens else 1.0 for t in entry.tokens)
            csv_matched_weight = sum(
                2.0 if t in entry.key_tokens else 1.0 for t in matched_csv_tokens
            )
            csv_recall = csv_matched_weight / csv_total_weight if csv_total_weight else 0.0

            # Conflicting part codes (e.g. 010-02904-20 vs 010-02906-10)
            if msg_codes and entry.part_codes and not (msg_codes & entry.part_codes):
                continue

            # Conflicting model/size numbers (e.g. Pocket 4 vs Pocket 3, 47mm vs 51mm, Fenix 8 vs 9)
            missing_nums = msg_num_tokens - entry.tokens - msg_codes
            csv_num_tokens = (
                frozenset(t for t in entry.key_tokens if is_number_token(t))
                - entry.part_codes
            )
            csv_missing_nums = csv_num_tokens - matched_csv_tokens
            if missing_nums and csv_missing_nums:
                continue

            number_penalty = 0.40 * len(missing_nums)

            # Hard series tier match (e.g. 'Fenix 9 Pro' vs 'Fenix 9', 'Osmo 360' vs 'Osmo 360 II')
            missing_tiers = msg_tier_tokens - matched_csv_tokens
            extra_series_tiers = (entry.tokens & SERIES_TIER_WORDS) - msg_tokens
            if missing_tiers or extra_series_tiers:
                continue

            # Gentle preference for non-series descriptor words (e.g. 'amoled', 'solar')
            extra_descriptors = (
                (entry.key_tokens & VARIANT_WORDS) - SERIES_TIER_WORDS - matched_csv_tokens
            )
            tier_penalty = 0.06 * len(extra_descriptors)

            # Two-way family agreement (e.g. 'fenix' vs 'enduro', 'osmo' vs 'rs')
            entry_family_tokens = entry.tokens & FAMILY_WORDS
            family_penalty = 0.0
            if (msg_family_tokens and not (msg_family_tokens & matched_csv_tokens)) or (
                entry_family_tokens and not (entry_family_tokens & matched_csv_tokens)
            ):
                family_penalty = 0.40

            # Penalize features explicitly negated in the message (e.g. 'No inReach')
            negation_penalty = 0.35 * len(negated_tokens & entry.tokens)

            # Conflicting colors (e.g. White vs Black, Graphite/Black vs Autumn Orange/Spark Orange)
            if msg_color_tokens and entry.color_tokens and not (msg_color_tokens & entry.color_tokens):
                continue

            # Penalize conflicting bundle configurations (e.g. Standard vs Adventure, Transmitter vs 1RX/Case)
            config_penalty = 0.0
            if msg_config_tokens and entry.config_tokens and not (msg_config_tokens & entry.config_tokens):
                config_penalty = 0.45

            score = (
                msg_coverage
                - number_penalty
                - tier_penalty
                - family_penalty
                - negation_penalty
                - config_penalty
            )
            if score >= threshold:
                scored.append((score, entry))
            elif 0.20 <= score < threshold:
                # Step 2: Re-match 20%-64% CSV candidates back against the group message
                reverse_score = (
                    csv_recall
                    - (0.25 * len(csv_missing_nums))
                    - family_penalty
                    - negation_penalty
                    - config_penalty
                )
                fallback_score = max(score, reverse_score)
                if len(matched_csv_tokens) >= 2 and fallback_score >= 0.55:
                    fallback_candidates.append((fallback_score, entry))

        if scored:
            top_score = max(s for s, _ in scored)
            matched = [(s, entry) for s, entry in scored if s >= top_score - 0.05]
            matched.sort(key=lambda item: item[0], reverse=True)
            return matched

        if fallback_candidates:
            top_fb = max(s for s, _ in fallback_candidates)
            matched = [(s, entry) for s, entry in fallback_candidates if s >= top_fb - 0.05]
            matched.sort(key=lambda item: item[0], reverse=True)
            return matched

        return []

    @staticmethod
    def _is_continuation_line(prev_line: str, curr_line: str) -> bool:
        """Return True only when curr_line continues a wrapped product from prev_line."""
        if prev_line.rstrip().endswith(","):
            return True
        if PART_CODE_RE.match(curr_line) or QUANTITY_RE.match(curr_line):
            return True
        first_word = curr_line.lstrip().split(None, 1)[0].strip(",.:;").lower()
        return first_word in {
            "mm",
            "мм",
            "артикул",
            "titanium",
            "silicone",
            "leather",
            "band",
            "bezel",
            "strap",
            "sapphire",
            "amoled",
            "solar",
        }

    @classmethod
    def _split_product_blocks(cls, text: str) -> List[str]:
        """Group wrapped continuation lines onto their product instead of merging unrelated lines."""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) <= 1:
            return lines

        blocks: List[str] = []
        last_raw_line = ""
        for line in lines:
            if blocks and cls._is_continuation_line(last_raw_line, line):
                blocks[-1] = f"{blocks[-1]} {line}"
            else:
                blocks.append(line)
            last_raw_line = line
        return blocks

    def match_all(
        self, text: str, matched_brand: Optional[str] = None, threshold: float = 0.65
    ) -> List[Tuple[float, ProductEntry]]:
        """Return all matching (score, product) pairs, grouping wrapped lines per product."""
        self.reload_if_changed()
        if not self._products:
            return []

        blocks = self._split_product_blocks(text)
        if len(blocks) > 1:
            results_by_name: Dict[str, Tuple[float, ProductEntry]] = {}
            for block in blocks:
                for score, entry in self._match_single(
                    block, matched_brand=None, threshold=threshold
                ):
                    existing = results_by_name.get(entry.name)
                    if existing is None or score > existing[0]:
                        results_by_name[entry.name] = (score, entry)
            if results_by_name:
                return list(results_by_name.values())

        return self._match_single(
            blocks[0] if blocks else text,
            matched_brand=matched_brand,
            threshold=threshold,
        )

    def match(
        self, text: str, matched_brand: Optional[str] = None, threshold: float = 0.65
    ) -> Optional[ProductEntry]:
        """Return the single best matching product, or None."""
        matches = self.match_all(text, matched_brand=matched_brand, threshold=threshold)
        return matches[0][1] if matches else None

    def update_stock(
        self, product_names: Set[str], in_stock: bool
    ) -> List[ProductEntry]:
        """Update stock (1 or 0) in products.csv for matching product names and reload."""
        if not product_names or not self.path.exists():
            return []

        with self.path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)

        if not fieldnames:
            return []

        fields = {f.strip().lower(): f for f in fieldnames if f}
        name_col = (
            fields.get("name")
            or fields.get("product")
            or fields.get("products")
            or fields.get("product_name")
            or fields.get("products name")
            or fields.get("product name")
            or fields.get("title")
        )
        stock_col = fields.get("stock") or fields.get("in_stock") or fields.get("status")
        if not name_col:
            return []
        if not stock_col:
            stock_col = "stock"
            fieldnames.append(stock_col)

        new_val = "1" if in_stock else "0"
        changed_names: Set[str] = set()
        for row in rows:
            row_name = (row.get(name_col) or "").strip()
            if row_name in product_names:
                row[stock_col] = new_val
                changed_names.add(row_name)

        if not changed_names:
            return []

        with self.path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        self._mtime = None
        self.reload_if_changed()
        return [p for p in self._products if p.name in changed_names]

    def upsert_product_row(
        self, code: str, name: str, price: str, in_stock: bool
    ) -> Optional[Tuple[str, ProductEntry]]:
        """Update price/stock for an existing product or append a new row to products.csv."""
        name = name.strip()
        code = code.strip()
        price = price.strip()
        if not name or not self.path.exists():
            return None

        with self.path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)

        if not fieldnames:
            return None

        fields = {f.strip().lower(): f for f in fieldnames if f}
        name_col = (
            fields.get("name")
            or fields.get("product")
            or fields.get("products")
            or fields.get("product_name")
            or fields.get("products name")
            or fields.get("product name")
            or fields.get("title")
        )
        price_col = fields.get("price")
        stock_col = fields.get("stock") or fields.get("in_stock") or fields.get("status")
        code_col = (
            fields.get("code")
            or fields.get("sku")
            or fields.get("part_number")
            or fields.get("article")
            or fields.get("products code")
            or fields.get("product code")
        )
        if not name_col or not price_col:
            return None
        if not stock_col:
            stock_col = "stock"
            fieldnames.append(stock_col)

        new_stock_val = "1" if in_stock else "0"
        target_name = name
        matched_row = None

        # 1. Exact name or exact part code match
        for row in rows:
            row_name = (row.get(name_col) or "").strip()
            row_code = (row.get(code_col) or "").strip() if code_col else ""
            if row_name.lower() == name.lower():
                matched_row = row
                break
            if code and (
                code == row_code
                or code in PART_CODE_RE.findall(f"{row_name} {row_code}")
            ):
                matched_row = row
                break

        # 2. Fallback to high-confidence ProductMatcher match
        if matched_row is None:
            hits = self.match_all(f"{code} {name}".strip(), threshold=0.85)
            if hits:
                best_name = hits[0][1].name
                for row in rows:
                    if (row.get(name_col) or "").strip() == best_name:
                        matched_row = row
                        break

        if matched_row is not None:
            if code and code_col:
                matched_row[code_col] = code
            if price:
                matched_row[price_col] = price
            matched_row[stock_col] = new_stock_val
            target_name = (matched_row.get(name_col) or "").strip()
            action = "updated"
        else:
            new_row = {col: "" for col in fieldnames}
            if code_col:
                new_row[code_col] = code
            new_row[name_col] = name
            new_row[price_col] = price
            new_row[stock_col] = new_stock_val
            rows.append(new_row)
            action = "added"

        with self.path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        self._mtime = None
        self.reload_if_changed()
        entry = next((p for p in self._products if p.name == target_name), None)
        return (action, entry) if entry else None

    def apply_csv_text(
        self, csv_text: str, preserve_out_of_stock: bool = True
    ) -> int:
        """Replace products.csv from downloaded CSV text, optionally keeping local stock=0 overrides."""
        local_out_of_stock: Set[str] = set()
        if preserve_out_of_stock:
            self.reload_if_changed()
            local_out_of_stock = {
                p.name.lower() for p in self._products if not p.in_stock
            }

        reader = csv.DictReader(csv_text.splitlines())
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
        if not fieldnames or not rows:
            return 0

        fields = {f.strip().lower(): f for f in fieldnames if f}
        name_col = (
            fields.get("name")
            or fields.get("product")
            or fields.get("products")
            or fields.get("product_name")
            or fields.get("products name")
            or fields.get("product name")
            or fields.get("title")
        )
        stock_col = fields.get("stock") or fields.get("in_stock") or fields.get("status")
        if not name_col:
            return 0
        if not stock_col:
            stock_col = "stock"
            fieldnames.append(stock_col)

        for row in rows:
            row_name = (row.get(name_col) or "").strip()
            if not row_name:
                continue
            if preserve_out_of_stock and row_name.lower() in local_out_of_stock:
                row[stock_col] = "0"
            elif not (row.get(stock_col) or "").strip():
                row[stock_col] = "1"

        with self.path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        self._mtime = None
        self.reload_if_changed()
        return len(self._products)
