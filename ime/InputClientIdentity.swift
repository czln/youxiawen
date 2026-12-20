import Foundation

/// Some IMK clients generate a new unique string for every call. Only compare
/// repeatable field IDs across events. Keep a session-local ID for other clients.
final class InputClientIdentity {
  private weak var owner: AnyObject?
  private var stableID: String?
  private var fallbackID: String?

  func reset() {
    owner = nil
    stableID = nil
    fallbackID = nil
  }

  func resolve(for target: AnyObject, read: () -> String?) -> String {
    if owner !== target {
      reset()
      owner = target
    }
    func sample() -> String {
      (read() ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    }
    let candidate = sample()
    // Re-check changes, including a proxy that starts returning a stable
    // field ID after its first few events. Keep the stable path to one read.
    if !candidate.isEmpty && (candidate == stableID || candidate == sample()) {
      stableID = candidate
      fallbackID = nil
      return candidate
    }
    stableID = nil
    if let fallbackID { return fallbackID }
    let local = UUID().uuidString
    fallbackID = local
    return local
  }
}
