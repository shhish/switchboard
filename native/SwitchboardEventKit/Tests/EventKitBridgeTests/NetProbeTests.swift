import Darwin
import Foundation
import Network
import Testing

@testable import EventKitBridge

@Test func lanProbeValidation() throws {
  for method in ["net.probe", "net.request_access"] {
    for host in ["\(ip(10, 0, 0, 1))", "172.16.0.1", "172.31.255.255", "\(ip(192, 168, 50, 2))"] {
      for scheme in ["http", "https"] {
        let args = ["url": "\(scheme)://\(host):8080/health"]
        let data = try JSONSerialization.data(withJSONObject: ["method": method, "args": args])
        #expect(throws: Never.self) { try Request(data: data) }
      }
    }
  }
}

@Test func invalidLanProbes() throws {
  let invalid = [
    "http://127.0.0.1/", "http://[::1]/", "http://localhost/", "http://8.8.8.8/",
    "http://169.254.1.1/", "http://172.15.0.1/", "http://172.32.0.1/", "http://192.169.0.1/",
    "http://\(ip(10, "01", 1, 1))/", "http://\(ip(10, 1, 1))/", "http://\(ip(10, 1, 1, 256))/", "http://0x0a000001/",
    "http://%31%30.0.0.1/", "http://167772161/", "http://user@\(ip(10, 0, 0, 1))/", "http://@\(ip(10, 0, 0, 1))/",
    "http://\(ip(10, 0, 0, 1))/?", "http://\(ip(10, 0, 0, 1))/#", "http://\(ip(10, 0, 0, 1))/?key=secret",
    "http://\(ip(10, 0, 0, 1))\\@8.8.8.8/", "ftp://\(ip(10, 0, 0, 1))/", "http://\(ip(10, 0, 0, 1)):0/",
    "http://\(ip(10, 0, 0, 1)):65536/", "http://\(ip(10, 0, 0, 1))/\n", "http://\(ip(10, 0, 0, 1))/" + String(repeating: "a", count: 200),
  ]
  for value in invalid {
    #expect(throws: (any Error).self) { try NetProbe.validate(value) }
  }
  for args: [String: Any] in [[:], ["url": true], ["url": "http://\(ip(10, 0, 0, 1))", "headers": [:]]] {
    let data = try JSONSerialization.data(withJSONObject: ["method": "net.probe", "args": args])
    #expect(throws: (any Error).self) { try Request(data: data) }
  }
}

/// A probe must leave nothing behind: a session per request once leaked 250-500 MB a day.
/// Runs in its own process, because the other tests allocate while this one measures.
@Test func probesReleaseTheirMemory() async {
  await #expect(processExitsWith: .success) {
    let listener = try NWListener(using: .tcp, on: .any)
    listener.newConnectionHandler = { connection in
      connection.start(queue: .global())
      connection.receive(minimumIncompleteLength: 1, maximumLength: 4096) { _, _, _, _ in
        let reply = "HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
        connection.send(
          content: Data(reply.utf8), completion: .contentProcessed { _ in connection.cancel() })
      }
    }
    let port = await withCheckedContinuation { (ready: CheckedContinuation<UInt16, Never>) in
      listener.stateUpdateHandler = { state in
        if case .ready = state { ready.resume(returning: listener.port!.rawValue) }
      }
      listener.start(queue: .global())
    }
    let url = URL(string: "http://127.0.0.1:\(port)/")!
    for _ in 0..<100 { _ = try await NetProbe.headers(for: URLRequest(url: url)) }  // Warm up.
    let before = footprintMB()
    for _ in 0..<1000 {
      let response = try await NetProbe.headers(for: URLRequest(url: url)) as? HTTPURLResponse
      precondition(response?.statusCode == 204)
    }
    // The listener here keeps about 7 MB. A session per probe added about 45 MB.
    precondition(footprintMB() - before < 20)
  }
}

private func footprintMB() -> Double {
  var info = rusage_info_current()
  _ = withUnsafeMutablePointer(to: &info) {
    $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) {
      proc_pid_rusage(getpid(), RUSAGE_INFO_CURRENT, $0)
    }
  }
  return Double(info.ri_phys_footprint) / 1_048_576
}
