import ipaddress
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import dns.exception
import dns.resolver

from mailroom.dns.resolver import LOOKUP_TIMEOUT

LISTED, NOT_LISTED, ERROR = "Listed", "Not Listed", "Error"
IP_ADDRESS, DOMAIN = "IP Address", "Domain"

LOOPBACK = ipaddress.ip_network("127.0.0.0/8")
REFUSAL_CODES = ipaddress.ip_network("127.255.255.0/24")  # Spamhaus's, for queries it will not answer
# Answers that say the blocklist turned the query down, not that the target is listed.
REFUSALS = {
    "127.0.0.1": "The blocklist refused the query. It may need a registered resolver or a paid feed.",
    "127.255.255.252": "The blocklist says its zone name is mistyped.",
    "127.255.255.254": "The blocklist refuses queries from public or open resolvers.",
    "127.255.255.255": "The blocklist refuses this resolver for making too many queries.",
}


@dataclass
class BlocklistAnswer:
    status: str
    codes: list[str] = field(default_factory=list)
    reason: str = ""


def get_query_label(target: str) -> str:
    """The name a blocklist zone is asked under: reversed octets or nibbles for an IP address
    (RFC 5782), the domain itself otherwise."""

    try:
        pointer = ipaddress.ip_address(target).reverse_pointer
    except ValueError:
        return target
    return pointer.removesuffix(".in-addr.arpa").removesuffix(".ip6.arpa")


def get_resolver(nameservers: list[str]) -> dns.resolver.Resolver:
    """The given nameservers, or this host's own resolver when there are none."""

    resolver = dns.resolver.Resolver(configure=not nameservers)
    if nameservers:
        resolver.nameservers = nameservers
    resolver.lifetime = LOOKUP_TIMEOUT
    return resolver


def lookup_all(target: str, zones: list[str], nameservers: list[str]) -> list[BlocklistAnswer]:
    """What each zone says about ``target``, in the order of ``zones``, asked in parallel."""

    resolver = get_resolver(nameservers)
    with ThreadPoolExecutor(max_workers=max(len(zones), 1)) as pool:
        return list(pool.map(lambda zone: lookup(target, zone, resolver), zones))


def lookup(target: str, zone: str, resolver: dns.resolver.Resolver) -> BlocklistAnswer:
    name = f"{get_query_label(target)}.{zone}"
    try:
        codes = sorted(record.to_text() for record in resolver.resolve(name, "A"))
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return BlocklistAnswer(NOT_LISTED)
    except dns.exception.DNSException as error:
        return BlocklistAnswer(ERROR, reason=str(error) or type(error).__name__)

    if refusal := get_refusal(codes):
        return BlocklistAnswer(ERROR, codes, refusal)
    return BlocklistAnswer(LISTED, codes, get_listing_reason(name, resolver))


def get_refusal(codes: list[str]) -> str | None:
    for code in codes:
        if code in REFUSALS:
            return REFUSALS[code]
        if ipaddress.ip_address(code) in REFUSAL_CODES:
            return f"The blocklist refused the query with {code}. Check its key or terms of use."
        if ipaddress.ip_address(code) not in LOOPBACK:
            return "The blocklist answered outside 127.0.0.0/8. Its zone may be gone or answer every name."
    return None


def get_listing_reason(name: str, resolver: dns.resolver.Resolver) -> str:
    """The TXT record most blocklists publish next to a listing, usually a link to delist."""

    try:
        answer = resolver.resolve(name, "TXT")
    except dns.exception.DNSException:
        return ""
    return " ".join(b"".join(record.strings).decode(errors="replace") for record in answer)
