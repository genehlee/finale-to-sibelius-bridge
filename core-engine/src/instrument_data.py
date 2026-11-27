from __future__ import annotations

INSTRUMENT_INFO: dict[str, tuple[str, str]] = {
    "2575136d-9927-47bd-a727-f554c169257e": ("Flute", "wind.flutes.flute"),
    "7423e6af-ab6f-41a4-832f-ffc6453c6bb5": ("Piccolo", "wind.flutes.piccolo"),
    "172a455a-d1b9-4a03-aa80-c863d587f209": ("Oboe", "wind.reed.oboe"),
    "b70397fa-18ef-4841-8ccb-d5a9602e457d": ("Oboe d'Amore", "wind.reed.oboe.damore"),
    "a16af0c1-8df8-476d-8d74-0d6e1972846b": ("Clarinet in B♭", "wind.reed.clarinet.bflat"),
    "ec6fcc9b-d539-4a4a-a677-92a37298fec1": ("Bassoon", "wind.reed.bassoon"),
    "4cb4cfa1-0b19-4053-8bf5-6b2cb0a2363b": ("Alto Saxophone", "wind.reed.saxophone.alto"),
    "616b3bf9-58df-4b44-8339-9f66461ac910": ("Horn in F", "brass.french-horn"),
    "69e76d62-3913-4e4a-bb6f-6c05be22abf8": ("Trumpet in B♭", "brass.trumpet.bflat"),
    "f0458710-e401-4a33-a9a7-bff5b24006df": ("Trumpet in C", "brass.trumpet.c"),
    "157d105d-c3a4-49ab-98ab-2b46102aa3dc": ("Trombone", "brass.trombone"),
    "059784fb-9d88-4a78-bd2d-09fe393496e5": ("Timpani", "drum.timpani"),
    "9605b878-9cdf-4e40-9716-3f64f1955c7f": ("Suspended Cymbal", "drum.cymbal.suspended"),
    "9579d8ec-cd47-4486-8129-3e3d938ddfd9": ("Tambourine", "drum.tambourine"),
    "96f52b63-ae8e-4c17-838f-b6632ba07f15": ("Glockenspiel", "metal.glockenspiel"),
    "ffe92b6a-0d8e-40e8-b9f8-e9637d04e917": ("Chimes", "metal.chimes"),
    "42cdb691-a98e-46ea-a32b-4008734bc10f": ("Vibraphone", "metal.vibraphone"),
    "776a2734-3f38-4cac-8fa2-90e62b368ec1": ("Piano", "keyboard.piano"),
    "38cd3cd9-3160-4baa-9bfd-c2d9f353dafd": ("Piano", "keyboard.piano"),
    "61131353-ade8-46e0-98fa-6c682ca1b5ae": ("Harp", "pluck.harp"),
    "d73cf404-a025-4395-a7d1-10d10e8e3b4c": ("String Ensemble", "strings.group"),
    "29d81c10-dfed-42e4-8d93-64af7d6d5689": ("Violin", "strings.violin"),
    "992dcb2b-64a2-454b-b043-2a530d24fc18": ("Viola", "strings.viola"),
    "33894688-c326-4f8f-b4e2-7a08745e7bcc": ("Cello", "strings.cello"),
    "4924f736-97a2-443d-b386-03de2ae6a848": ("Double Bass", "strings.contrabass"),
    "b35a14d8-c981-4b8a-a7e4-9a2f8f6be99a": ("Soprano", "voice.soprano"),
    "03844f81-9f10-431d-813c-659d7533b794": ("Tenor", "voice.tenor"),
    "6637f6a3-8f69-4dbf-9654-2287933ee7d3": ("Baritone", "voice.baritone"),
    "e9a8eb68-25a0-4c9b-81a1-6e0517ca15be": ("Bass", "voice.bass"),
    "07639481-d9a4-4c3a-b754-f454002bb742": ("Voice", "voice.vocals"),
}


def instrument_info(uuid: object) -> tuple[str, str] | None:
    if isinstance(uuid, str):
        return INSTRUMENT_INFO.get(uuid)
    return None
