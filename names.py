"""Random public names for new accounts: "Silver Doctor", "Smart Donkey".

In English for everyone, like a nickname: other languages would need gender and
word order for each pair. Only words that stay friendly in any combination.
"""
import secrets

ADJECTIVES = """
    Amber Ancient Awake Brave Bright Bronze Calm Cheerful Clever Cosmic Cosy Crimson Curious Daring Dreamy
    Early Elegant Emerald Epic Faithful Famous Fancy Fearless Friendly Gentle Golden Grumpy Happy Humble Hungry
    Jolly Kind Lazy Little Lucky Lunar Magic Mellow Merry Mighty Modest Mysterious Nice Noble Patient Polite
    Punctual Quick Quiet Royal Shy Silent Silver Sleepy Smart Snowy Solar Speedy Sunny Tidy Velvet Wandering
    Whispering Wise Witty
""".split()

NOUNS = """
    Alpaca Astronaut Baker Bard Bird Biscuit Botanist Breakfast Bug Captain Cat Cloud Coffee Comet Croissant
    Crown Detective Doctor Dog Dolphin Donkey Fish Flamingo Fox Gardener Ghost Giraffe Hedgehog Heron Inventor
    Koala Lantern Lemon Librarian Lighthouse Llama Magician Mango Meteor Muffin Navigator Octopus Otter Owl Pancake
    Panda Penguin Pianist Pilot Poet Pumpkin Rabbit Raven Robot Rocket Sailor Snail Sparrow Squirrel Storm
    Teapot Toucan Turtle Umbrella Violin Waffle Walrus Whale Wizard Zebra
""".split()


def invent(crowded: bool = False) -> str:
    """A name; `crowded` adds a number, for when plain ones keep being taken."""
    name = f"{secrets.choice(ADJECTIVES)} {secrets.choice(NOUNS)}"
    return f"{name} {secrets.randbelow(9000) + 1000}" if crowded else name
