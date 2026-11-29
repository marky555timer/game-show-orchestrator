"""Add Tracks 3 (2026-11-28, 52 songs from F:\\Megan DJ Friend Music\\My Music, picked to fill the thin areas:
country, hip-hop, R&B/soul, dance): source-name prefix -> artist, title, year, genre, energy_rank, slow_dance,
light energy, never_charted. EXPLICIT lists the songs whose lyrics need the explicit flag."""
O, R, D, K, P, C, H = "Oldies/Classic", "R&B/Soul", "Dance/Electronic", "Rock", "Adult Top 40", "Country", "Hip-Hop/Rap"
T, F = True, False
SPECS = [
    # country
    ("001", "Patsy Cline", "Crazy", 1961, C, 1, T, "slow", F),
    ("002", "Dolly Parton", "Here You Come Again", 1977, C, 3, F, "fast", F),
    ("003", "Lonestar", "Amazed", 1999, C, 2, T, "slow", F),
    ("004", "Lonestar", "I'm Already There", 2001, C, 2, F, "slow", F),
    ("005", "Toby Keith", "Courtesy of the Red, White and Blue (The Angry American)", 2002, C, 4, F, "fast", F),
    ("006", "Toby Keith & Willie Nelson", "Beer for My Horses", 2003, C, 3, F, "dark", F),
    ("007", "Toby Keith", "I Wanna Talk About Me", 2001, C, 4, F, "fast", F),
    ("008", "Kenny Chesney", "She Thinks My Tractor's Sexy", 1999, C, 4, F, "fast", F),
    ("009", "Garth Brooks", "The Thunder Rolls", 1991, C, 3, F, "dark", F),
    ("010", "Garth Brooks", "Callin' Baton Rouge", 1994, C, 5, F, "fast", F),
    ("011", "George Strait", "Ocean Front Property", 1987, C, 3, F, "fast", F),
    ("012", "Reba McEntire", "Fancy", 1990, C, 3, F, "dark", F),
    ("013", "Rascal Flatts", "Bless the Broken Road", 2004, C, 2, T, "slow", F),
    ("014", "Dixie Chicks", "Wide Open Spaces", 1998, C, 3, F, "fast", F),
    ("015", "Dixie Chicks", "Cowboy Take Me Away", 1999, C, 2, T, "slow", F),
    ("016", "Shania Twain", "Come On Over", 1997, C, 4, F, "fast", F),
    ("017", "Shania Twain", "Ka-Ching!", 2002, C, 4, F, "fast", F),
    ("018", "Joe Diffie", "John Deere Green", 1993, C, 4, F, "fast", F),
    ("019", "Joe Diffie", "Pickup Man", 1994, C, 4, F, "fast", F),
    ("020", "Brooks & Dunn", "Brand New Man", 1991, C, 4, F, "fast", F),
    ("021", "The Charlie Daniels Band", "Long Haired Country Boy", 1974, C, 3, F, "fast", F),
    ("022", "Billy Currington", "Don't", 2008, C, 2, F, "slow", F),
    # hip-hop
    ("023", "Nelly", "Hot in Herre", 2002, H, 5, F, "fast", F),
    ("024", "Nelly", "Ride wit Me", 2001, H, 5, F, "fast", F),
    ("025", "Eminem", "Stan", 2000, H, 2, F, "dark", F),
    ("026", "Eminem", "My Name Is", 1999, H, 4, F, "fast", F),
    ("027", "Eminem", "The Way I Am", 2000, H, 3, F, "dark", F),
    ("028", "Eminem", "Just Lose It", 2004, H, 4, F, "fast", F),
    ("029", "OutKast", "The Way You Move", 2003, H, 5, F, "fast", F),
    ("030", "OutKast", "So Fresh, So Clean", 2000, H, 4, F, "fast", F),
    ("031", "Snoop Doggy Dogg", "Gin and Juice", 1994, H, 4, F, "dark", F),
    ("032", "Quad City DJ's", "C'mon N' Ride It (The Train)", 1996, H, 5, F, "fast", F),
    ("033", "Coolio", "Fantastic Voyage", 1994, H, 4, F, "fast", F),
    ("034", "Vanilla Ice", "Play That Funky Music", 1990, H, 4, F, "fast", F),
    # R&B / soul
    ("035", "Michael Jackson", "Man in the Mirror", 1988, R, 3, F, "slow", F),
    ("036", "Michael Jackson", "Human Nature", 1983, R, 2, T, "slow", F),
    ("037", "Michael Jackson", "P.Y.T. (Pretty Young Thing)", 1983, R, 5, F, "fast", F),
    ("038", "Michael Jackson", "You Rock My World", 2001, R, 4, F, "fast", F),
    ("039", "The Jacksons", "Blame It on the Boogie", 1978, D, 5, F, "fast", F),
    ("040", "The Jacksons", "Shake Your Body (Down to the Ground)", 1979, D, 5, F, "fast", F),
    ("041", "Stevie Wonder", "Part-Time Lover", 1985, R, 4, F, "fast", F),
    ("042", "Stevie Wonder", "My Cherie Amour", 1969, R, 2, T, "slow", F),
    ("043", "Stevie Wonder", "Master Blaster (Jammin')", 1980, R, 5, F, "fast", F),
    ("044", "Mariah Carey & Boyz II Men", "One Sweet Day", 1995, R, 1, T, "slow", F),
    ("045", "Mary J. Blige", "Family Affair", 2001, R, 5, F, "fast", F),
    ("046", "Rihanna", "SOS", 2006, D, 5, F, "fast", F),
    ("047", "Earth, Wind & Fire", "Fantasy", 1977, R, 4, F, "fast", F),
    ("048", "The Staple Singers", "Respect Yourself", 1971, R, 4, F, "fast", F),
    ("049", "Fontella Bass", "Rescue Me", 1965, O, 4, F, "fast", F),
    ("050", "Ray Charles", "What'd I Say", 1959, O, 5, F, "fast", F),
    # dance
    ("051", "C+C Music Factory", "Gonna Make You Sweat (Everybody Dance Now)", 1990, D, 5, F, "fast", F),
    # 052-055 (Outhere Brothers, Republica, Pointer Sisters, Black Box) dropped: the only copies on the drive
    # are from continuous-mix / sports compilations that run straight into the next track
    ("056", "Natasha Bedingfield", "Unwritten", 2004, P, 3, F, "fast", F),
]
# (the OutKast tracks come from the [Clean] albums, so they are not on this list)
EXPLICIT = {"Stan", "My Name Is", "The Way I Am", "Just Lose It", "Gin and Juice", "Ride wit Me", "Hot in Herre"}
