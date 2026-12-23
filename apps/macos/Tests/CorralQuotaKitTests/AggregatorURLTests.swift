import Testing

@testable import CorralQuotaKit

@Suite("APP-50: where the read token may go")
struct AggregatorURLTests {
    @Test("APP-50: HTTPS, and HTTP to loopback or a tailnet address, are allowed", arguments: [
        ("https://quota.example.com", "https://quota.example.com"),
        ("https://quota.example.com:8443/", "https://quota.example.com:8443"),
        ("https://203.0.113.9", "https://203.0.113.9"),
        ("http://127.0.0.1:8787", "http://127.0.0.1:8787"),
        ("http://[::1]:8787", "http://[::1]:8787"),
        ("http://localhost:8787", "http://127.0.0.1:8787"),
        ("http://100.64.0.5:8787", "http://100.64.0.5:8787"),
        ("http://100.127.255.254", "http://100.127.255.254"),
        (" HTTP://100.64.0.5:8787 ", "http://100.64.0.5:8787"),
    ])
    func allowed(text: String, origin: String) {
        #expect(AggregatorURL(text)?.origin == origin)
    }

    @Test("APP-50: HTTP to any other address or name is refused", arguments: [
        "http://203.0.113.9:8787", "http://192.168.1.5:8787", "http://10.0.0.5", "http://100.63.255.255",
        "http://100.128.0.1", "http://quota.example.com", "http://studio-b:8787", "http://[2001:db8::1]:8787",
        "http://127.0.0.1.example.com", "http://2130706433", "http://0x7f.0.0.1", "http://127.1",
    ])
    func refusedHTTP(text: String) {
        #expect(AggregatorURL(text) == nil)
    }

    @Test("APP-50: anything but a plain origin is refused", arguments: [
        "", "100.64.0.5:8787", "ftp://127.0.0.1", "file:///tmp/x", "https://", "https://user@quota.example.com",
        "http://127.0.0.1@203.0.113.9", "https://quota.example.com/path", "https://quota.example.com?x=1",
        "https://quota.example.com#x", "http://127.0.0.1:0", "http://127.0.0.1:65536", "https://a b.example.com",
        "http://127.0.0.1\n.example.com", "https://[zz]",
    ])
    func refusedShape(text: String) {
        #expect(AggregatorURL(text) == nil)
    }
}
