"""Place names behind `parse_country`, and the Indian cities that a free-text location names.

In the name tables each key is an ISO alpha-2 code (XX: regions outside India) and each value
its names, separated by "|"."""

from __future__ import annotations

import re
from functools import lru_cache

from lynxlib.documents.text import fold

COUNTRIES = {
    "US": "usa|united states|united states of america|us|u s|u s a|america",
    "GB": "uk|u k|united kingdom|england|scotland|wales|northern ireland|gb|great britain",
    "DE": "germany|deutschland",
    "IN": "india",
    "CA": "canada",
    "FR": "france",
    "NL": "netherlands|the netherlands|holland",
    "ES": "spain|españa",
    "IT": "italy|italia",
    "IE": "ireland",
    "PL": "poland",
    "PT": "portugal",
    "SE": "sweden",
    "NO": "norway",
    "DK": "denmark",
    "FI": "finland",
    "CH": "switzerland",
    "AT": "austria",
    "BE": "belgium",
    "AU": "australia",
    "NZ": "new zealand",
    "SG": "singapore",
    "JP": "japan",
    "CN": "china",
    "HK": "hong kong",
    "KR": "south korea|korea|republic of korea",
    "BR": "brazil|brasil",
    "MX": "mexico|méxico",
    "AR": "argentina",
    "IL": "israel",
    "AE": "uae|u a e|united arab emirates",
    "CZ": "czechia|czech republic",
    "RO": "romania",
    "HU": "hungary",
    "GR": "greece",
    "TR": "turkey|türkiye",
    "ZA": "south africa",
    "NG": "nigeria",
    "KE": "kenya",
    "EG": "egypt",
    "SA": "saudi arabia",
    "PK": "pakistan",
    "BD": "bangladesh",
    "ID": "indonesia",
    "MY": "malaysia",
    "PH": "philippines",
    "TH": "thailand",
    "VN": "vietnam",
    "TW": "taiwan",
    "CL": "chile",
    "CO": "colombia",
    "PE": "peru",
    "UA": "ukraine",
    "LT": "lithuania",
    "LV": "latvia",
    "EE": "estonia",
    "BG": "bulgaria",
    "RS": "serbia",
    "HR": "croatia",
    "LU": "luxembourg",
    "XX": "americas|north america|latin america|latam|emea",  # regions outside India
}

CITIES = {
    "GB": "london|manchester|edinburgh",
    "DE": "berlin|munich|münchen|hamburg|frankfurt",
    "FR": "paris",
    "CA": "toronto|vancouver|montreal|montréal",
    "AU": "sydney|melbourne",
    "NL": "amsterdam",
    "IE": "dublin",
    "JP": "tokyo",
    "SG": "singapore",
    "US": "san francisco|new york|seattle|austin|boston|chicago|los angeles",
    "IL": "tel aviv",
    "CH": "zurich|zürich",
    "SE": "stockholm",
    "ES": "madrid|barcelona",
    "PL": "warsaw",
    "PT": "lisbon",
    "BR": "são paulo|sao paulo",
    "MX": "mexico city",
    "PH": "manila|cebu",
    "AE": "dubai",
}

# US state codes, separated by spaces
STATES = (
    "al ak az ar ca co ct de dc fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh "
    "nj nm ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy"
)

STATE_NAMES = {
    "US": "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|"
    "hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|"
    "massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|"
    "new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|"
    "oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|"
    "texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming"
}

# Canadian province codes
PROVINCES = frozenset({"on", "bc", "qc", "ab"})

INDIA = {
    "IN": "bangalore|bengaluru|mumbai|bombay|navi mumbai|thane|delhi|new delhi|gurugram|"
    "gurgaon|"
    "noida|greater noida|faridabad|ghaziabad|sonipat|manesar|hyderabad|secunderabad|pune|"
    "chennai|madras|sriperumbudur|hosur|kolkata|calcutta|howrah|durgapur|siliguri|ahmedabad|"
    "gandhinagar|gift city|gandhi nagar|gandhidham|gandhi dham|surat|vadodara|baroda|rajkot|"
    "jamnagar|bhavnagar|vapi|ankleshwar|"
    "jaipur|jodhpur|udaipur|ajmer|bikaner|bhiwadi|lucknow|kanpur|agra|varanasi|prayagraj|"
    "allahabad|meerut|aligarh|bareilly|moradabad|gorakhpur|nagpur|nashik|nasik|aurangabad|kolhapur|"
    "solapur|ahmednagar|indore|bhopal|gwalior|jabalpur|raipur|bhilai|bhubaneswar|cuttack|"
    "rourkela|visakhapatnam|vizag|vijayawada|guntur|tirupati|nellore|kakinada|rajahmundry|"
    "kurnool|warangal|coimbatore|madurai|tiruchirappalli|trichy|tiruchi|salem|tirunelveli|"
    "vellore|erode|karur|tiruppur|chengalpattu|kanchipuram|mysore|mysuru|mangalore|mangaluru|"
    "hubli|hubballi|belgaum|belagavi|manipal|tumkur|tumakuru|kochi|cochin|thiruvananthapuram|"
    "trivandrum|kozhikode|calicut|thrissur|kollam|kottayam|palakkad|kannur|patna|ranchi|"
    "jamshedpur|dhanbad|guwahati|gangtok|shillong|imphal|chandigarh|mohali|panchkula|ludhiana|amritsar|"
    "jalandhar|dehradun|haridwar|pantnagar|shimla|srinagar|jammu|goa|panaji|pondicherry|"
    "puducherry|karnataka|tamil nadu|telangana|andhra pradesh|maharashtra|haryana|"
    "uttar pradesh|west bengal|gujarat|rajasthan|kerala|madhya pradesh|punjab|bihar|jharkhand|"
    "chhattisgarh|odisha|orissa|assam|uttarakhand|himachal pradesh|jammu and kashmir|"
    "national capital region"
}

# Indian state codes as they are commonly written: "Chennai, TN", "Hyderabad, TS, IN",
# "IN, KA, Pune".
INDIA_CODES = frozenset(
    [
        "ka",
        "tn",
        "ts",
        "tg",
        "ap",
        "mh",
        "dl",
        "hr",
        "up",
        "wb",
        "gj",
        "rj",
        "kl",
        "mp",
        "pb",
        "br",
        "jh",
        "cg",
        "ct",
        "od",
        "uk",
        "as",
        "ch",
        "ga",
    ]
)

# Indian city abbreviations, as in "HYD/BLR/GGM"
INDIA_OFFICES = frozenset({"blr", "hyd", "ggm", "ncr"})

# --- cities ---------------------------------------------------------------------------------------

# Canonical name: other spellings, short forms and well-known areas of the city.
_ALIASES = {
    "Bengaluru": "bangalore|bengalore|banglore|bengaluru urban|blr|whitefield|electronic city|"
    "electronics city|koramangala|marathahalli|bellandur",
    "Hyderabad": "secunderabad|hyd|cyberabad|hitec city|hitech city|gachibowli|madhapur",
    "Mumbai": "bombay|mumbai city|mumbai suburban|andheri|goregaon|powai|bandra|worli|lower parel",
    "Navi Mumbai": "airoli|belapur",
    "Pune": "poona|pimpri chinchwad|pimpri|chinchwad|hinjewadi|hinjawadi|kharadi|magarpatta|chakan",
    "Chennai": "madras|sholinganallur|siruseri|taramani|guindy|oragadam",
    "Delhi": "new delhi|delhi ncr|ncr|national capital region|south delhi|north delhi|east delhi|"
    "west delhi",
    "Gurugram": "gurgaon|gurugaon|ggm|ggn",
    "Kolkata": "calcutta|salt lake city",
    "Ahmedabad": "amdavad|sanand",
    "Gandhinagar": "gandhi nagar|gift city",
    "Gandhidham": "gandhi dham",
    "Vadodara": "baroda",
    "Thiruvananthapuram": "trivandrum",
    "Kochi": "cochin|ernakulam|kakkanad",
    "Kozhikode": "calicut",
    "Thrissur": "trichur",
    "Kannur": "cannanore",
    "Alappuzha": "alleppey",
    "Kollam": "quilon",
    "Palakkad": "palghat",
    "Mysuru": "mysore",
    "Mangaluru": "mangalore",
    "Hubballi": "hubli",
    "Belagavi": "belgaum",
    "Tumakuru": "tumkur",
    "Ballari": "bellary",
    "Shivamogga": "shimoga",
    "Kalaburagi": "gulbarga",
    "Davanagere": "davangere",
    "Vijayapura": "bijapur",
    "Visakhapatnam": "vizag|vishakhapatnam|vishakapatnam",
    "Vijayawada": "bezawada",
    "Rajahmundry": "rajamahendravaram",
    "Tiruchirappalli": "trichy|tiruchi",
    "Thoothukudi": "tuticorin",
    "Thanjavur": "tanjore",
    "Kanchipuram": "kancheepuram",
    "Tiruppur": "tirupur",
    "Puducherry": "pondicherry",
    "Prayagraj": "allahabad",
    "Varanasi": "banaras|benares",
    "Nashik": "nasik",
    "Chhatrapati Sambhajinagar": "aurangabad|sambhajinagar",
    "Ahmednagar": "ahilyanagar",
    "Mohali": "sas nagar|sahibzada ajit singh nagar",
    "Guwahati": "gauhati",
    "Goa": "panaji|panjim|margao|vasco da gama|verna",
    "Noida": "gautam buddha nagar|gautam budh nagar",
    "Jamshedpur": "tatanagar",
    "Bokaro": "bokaro steel city",
}
# Cities that `INDIA` lacks, so `parse_country` does not know them.
_MORE = (
    "nagercoil|dindigul|sri city|dholera|pithampur|baddi|rudrapur|silvassa|daman|mehsana|"
    "bharuch|dahej|halol|morbi|mundra|satara|sangli|ratnagiri|jalgaon|akola|amravati|latur|nanded|"
    "chandrapur|panvel|raigad|bhiwandi|alwar|neemrana|bhilwara|rewari|karnal|panipat|rohtak|"
    "hisar|ambala|yamunanagar|bahadurgarh|kundli|patiala|bathinda|zirakpur|roorkee|rishikesh|"
    "haldwani|jhansi|mathura|saharanpur|muzaffarnagar|firozabad|asansol|kharagpur|haldia|deoghar|"
    "muzaffarpur|bhagalpur|sambalpur|berhampur|jharsuguda|bilaspur|korba|ujjain|dewas|satna|udupi|"
    "bidar|karimnagar|nizamabad|khammam|anantapur|kadapa|eluru|ongole|malappuram|agartala|aizawl|"
    "kohima|itanagar|silchar|dibrugarh|jorhat|port blair|namakkal|pollachi|cuddalore"
)
# Also names of people, streets and other things: a city only when it is the whole part.
_WHOLE_PART = "Anand|Sagar|Hassan|Kota|Gaya|Leh|Una|Sikar|Angul|Durg|Rewa|Puri|Mandya"
_INDIA_STATES = (
    "karnataka|tamil nadu|telangana|andhra pradesh|maharashtra|haryana|uttar pradesh|west bengal|"
    "gujarat|rajasthan|kerala|madhya pradesh|punjab|bihar|jharkhand|chhattisgarh|odisha|orissa|"
    "assam|uttarakhand|himachal pradesh|jammu and kashmir"
)


def _city_names() -> dict[str, str]:
    table: dict[str, str] = {}
    for city, others in _ALIASES.items():
        table.update(dict.fromkeys([fold(city), *others.split("|")], city))
    states = set(_INDIA_STATES.split("|"))
    for name in f"{INDIA['IN']}|{_MORE}".split("|"):
        if name not in states:
            table.setdefault(name, name.title())
    return table


CITY_NAMES = _city_names()  # Indian cities: spelling -> canonical name
_WHOLE = {fold(name): name for name in _WHOLE_PART.split("|")}
_CITY = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(n.replace(" ", r"[\s._-]*") for n in sorted(CITY_NAMES, key=len, reverse=True))
    + r")(?![a-z0-9])"
)
# American towns with an Indian city's name, told apart by the state or ZIP code after them.
# New York and Washington are left out: "Delhi, New York" is more often a list of cities.
_STATE_NAMES = "|".join(
    n for n in STATE_NAMES["US"].split("|") if n not in ("new york", "washington")
)
_STATE_CODES = "|".join(c.upper() for c in STATES.split() if c != "in" and c not in INDIA_CODES)
_AMERICAN = re.compile(
    r"(?i:\bwinston[\s-]*salem\b)|(?i:\b(?:salem|delhi|madras|calcutta|bombay)\b)[\s,-]+"
    rf"(?:(?i:{_STATE_NAMES})\b|[A-Z]{{2}}\s+\d{{5}}(?!\d)|(?:{_STATE_CODES})\s*$)"
)
SEPARATORS = re.compile(r"[;|\n]")  # between several places
_PARTS = re.compile(r"[^,;|/()\n–—-]+")
_GAPS = re.compile(r"[\s._-]+")
_SQUASHED = {name.replace(" ", ""): city for name, city in CITY_NAMES.items()}


def is_american_town(place: str) -> bool:
    """Whether one place is an American town with an Indian city's name: "Salem, NH 03079"."""
    return "india" not in place.lower() and bool(_AMERICAN.search(place))


@lru_cache(maxsize=32768)
def cities(location: str | None) -> tuple[str, ...]:
    """Every Indian city named, by its canonical name, in order and without repeats:
    "Gurgaon / Bangalore" is Gurugram, Bengaluru."""
    if not location:
        return ()
    parts = SEPARATORS.split(location)
    kept = [p for p in parts if not is_american_town(p)]
    text = fold(location if len(kept) == len(parts) else ";".join(kept))
    found = [(m.start(), _SQUASHED[_GAPS.sub("", m[0])]) for m in _CITY.finditer(text)]
    found += [
        (m.start(), city) for m in _PARTS.finditer(text) if (city := _WHOLE.get(m[0].strip()))
    ]
    return tuple(dict.fromkeys(city for _, city in sorted(found)))


def canonical_city(name: str) -> str | None:
    """The one name of an Indian city, or None for anything that is not exactly a city."""
    key = _GAPS.sub(" ", fold(name)).strip()
    return CITY_NAMES.get(key) or _WHOLE.get(key)
