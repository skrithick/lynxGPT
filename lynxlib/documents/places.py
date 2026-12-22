"""Place names behind `parse_country`: data only.

In the name tables each key is an ISO alpha-2 code (XX: regions outside India) and each value
its names, separated by "|"."""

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
