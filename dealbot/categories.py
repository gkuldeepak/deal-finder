"""Cross-merchant category normalisation using weighted keyword rules."""
from __future__ import annotations

import re

CATEGORIES = [
    "Mobile Phones", "Laptops & Computers", "Electronics", "Home Appliances", "Kitchen Appliances", "Fashion",
    "Footwear", "Beauty & Personal Care", "Grocery", "Fruits & Vegetables", "Dairy", "Snacks & Beverages",
    "Household Essentials", "Furniture", "Gaming", "Sports & Fitness", "Baby Products", "Health & Wellness",
    "General Merchandise",
]

# (category, keywords). Multi-word keywords are matched as phrases; single words on word boundaries.
_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("Mobile Phones", ("smartphone", "smartphones", "mobile phone", "mobile phones", "iphone", "galaxy s", "galaxy a",
                       "galaxy m", "galaxy z", "redmi", "oneplus nord", "pixel", "5g phone", "feature phone", "vivo y",
                       "oppo reno", "realme narzo", "motorola edge", "nothing phone", "mobiles")),
    ("Laptops & Computers", ("laptop", "laptops", "notebook pc", "macbook", "chromebook", "desktop", "monitor", "cpu",
                             "computer", "computers", "tablet", "tablets", "ipad", "ssd", "hard disk", "keyboard",
                             "mouse", "printer", "router", "pendrive", "pen drive", "graphics card", "ram module")),
    ("Gaming", ("gaming", "playstation", "ps5", "ps4", "xbox", "nintendo", "controller", "gamepad", "gaming headset",
                "gaming mouse", "gaming chair", "console")),
    ("Electronics", ("earbuds", "earphones", "headphones", "headphone", "neckband", "tws", "speaker", "soundbar",
                     "smartwatch", "smart watch", "watch", "television", "tv", "led tv", "camera", "power bank",
                     "charger", "cable", "adapter", "trimmer", "shaver", "electronics", "audio", "wearable",
                     "wearables", "projector", "home theatre", "phone case", "screen protector", "smart band",
                     "accessories", "car charger", "dashcam", "bluetooth", "hair dryer", "straightener")),
    ("Kitchen Appliances", ("mixer grinder", "mixer", "grinder", "juicer", "air fryer", "microwave", "oven", "toaster",
                            "kettle", "induction", "cooktop", "chimney", "coffee maker", "blender", "cookware",
                            "kadai", "pressure cooker", "tawa", "dinner set", "kitchen", "bottle", "flask", "lunch box",
                            "water purifier", "sandwich maker", "otg")),
    ("Home Appliances", ("refrigerator", "fridge", "washing machine", "air conditioner", "ac ", "air purifier",
                         "vacuum", "geyser", "water heater", "fan", "fans", "air cooler", "cooler", "iron",
                         "dishwasher", "inverter", "home appliances", "appliances", "heater", "humidifier")),
    ("Furniture", ("mattress", "sofa", "bed", "chair", "table", "wardrobe", "pillow", "furniture", "recliner",
                   "bookshelf", "cushion", "bedsheet", "comforter")),
    ("Footwear", ("shoes", "shoe", "sneakers", "sneaker", "sandals", "slippers", "flip flops", "footwear", "loafers",
                  "boots", "heels", "clogs", "slides", "running shoes")),
    ("Fashion", ("t-shirt", "tshirt", "shirt", "shirts", "jeans", "trousers", "kurta", "kurti", "saree", "dress",
                 "jacket", "hoodie", "sweatshirt", "innerwear", "boxers", "briefs", "trunks", "joggers", "shorts",
                 "lehenga", "dupatta", "fashion", "apparel", "clothing", "bag", "backpack", "luggage", "trolley",
                 "wallet", "sunglasses", "jewellery", "suitcase", "cabin", "vest", "socks", "polo", "co-ord")),
    ("Beauty & Personal Care", ("serum", "sunscreen", "face wash", "facewash", "moisturiser", "moisturizer", "lipstick",
                                "kajal", "foundation", "shampoo", "conditioner", "hair oil", "body wash", "perfume",
                                "deodorant", "fragrance", "beard", "skincare", "skin care", "makeup", "cosmetics",
                                "beauty", "toner", "cleanser", "face cream", "body lotion", "lip balm", "nail",
                                "razor", "shaving", "eau de parfum", "hair care", "personal care", "soap")),
    ("Baby Products", ("baby", "diaper", "diapers", "infant", "toddler", "kids", "newborn", "wipes")),
    ("Health & Wellness", ("protein", "whey", "vitamin", "supplement", "multivitamin", "ayurvedic", "capsules",
                           "tablets for", "immunity", "health", "wellness", "omega", "glucometer", "bp monitor",
                           "oximeter", "thermometer", "massager", "nutrition")),
    ("Sports & Fitness", ("yoga mat", "dumbbell", "treadmill", "cycle", "bicycle", "cricket", "football", "badminton",
                          "fitness", "gym", "sports", "skipping rope", "resistance band")),
    ("Fruits & Vegetables", ("fruits", "vegetables", "fresh fruit", "apple fresh", "banana", "onion", "tomato",
                             "potato", "mango", "exotic fruits")),
    ("Dairy", ("milk", "curd", "paneer", "butter", "cheese", "ghee", "dahi", "yogurt", "yoghurt", "dairy")),
    ("Snacks & Beverages", ("snack", "snacks", "chips", "namkeen", "biscuits", "cookies", "chocolate", "coffee", "tea",
                            "juice", "beverage", "beverages", "soft drink", "energy drink", "nuts", "dry fruits",
                            "makhana", "trail mix", "granola", "muesli", "protein bar", "bars", "oats", "cereal")),
    ("Grocery", ("atta", "rice", "dal", "pulses", "oil", "masala", "spices", "sugar", "salt", "flour", "grocery",
                 "staples", "honey", "peanut butter", "sauce", "pickle", "noodles", "pasta", "jaggery", "seeds")),
    ("Household Essentials", ("detergent", "dishwash", "cleaner", "floor cleaner", "toilet", "tissue", "garbage bag",
                              "air freshener", "mosquito", "laundry", "household", "cleaning", "repellent")),
]

_COMPILED = [
    (cat, [re.compile(r"(?<![a-z0-9])" + re.escape(k.strip()) + r"(?![a-z0-9])") for k in kws])
    for cat, kws in _RULES
]
# accessories that mention phones/laptops must not become phones/laptops
_ACCESSORY = re.compile(r"\b(case|cover|tempered|screen guard|protector|charger|cable|stand|holder|skin|sleeve|"
                        r"adapter|mount|strap)\b")


def normalize_category(raw: str | None, name: str, hint: str | None = None) -> str:
    raw_l = (raw or "").lower()
    name_l = (name or "").lower()
    scores: dict[str, float] = {}
    for cat, pats in _COMPILED:
        s = 0.0
        for p in pats:
            if raw_l and p.search(raw_l):
                s += 3
            if p.search(name_l):
                s += 1
        if s:
            scores[cat] = s
    if hint and hint in CATEGORIES:
        scores[hint] = scores.get(hint, 0) + 1.5
    if not scores:
        return "General Merchandise"
    if _ACCESSORY.search(name_l):
        for c in ("Mobile Phones", "Laptops & Computers"):
            if c in scores:
                scores["Electronics"] = scores.get("Electronics", 0) + scores.pop(c)
    order = {c: i for i, c in enumerate(CATEGORIES)}
    return max(scores.items(), key=lambda kv: (kv[1], -order[kv[0]]))[0]
