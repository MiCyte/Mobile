import Capacitor
import Foundation
import Security
import WebKit

/// The accounts signed in on this phone, and the switch between them (the operator,
/// 2026-11-30: "I don't seem to be able to switch accounts that I am signed into on the app").
///
/// A sign-in on the dashboard IS its cookies: the sign-in proxy's session on micyte.com and
/// the identity provider's own on its host. So an account is remembered by keeping a copy of
/// those cookies in the Keychain, on this device only, and switching puts one account's copy
/// back in the web view in place of the other's. No password is kept, and nothing here hands
/// a cookie to the page: the page learns only each account's name.
///
/// Called from the page as `Capacitor.nativePromise("MiCyteAccounts", <method>, <options>)`:
///
///   remember {account, label}   keep the signed-in account's session under `account`
///   list                        the accounts kept: [{account, label, saved}]
///   switchTo {account, from}    keep `from`'s session, put `account`'s back, open the dashboard
///   add {from}                  keep `from`'s session, sign out of nothing, open the sign-in
///   forget {account}            drop `account` from this phone (Sign out calls it first)
///
/// A session the server has since ended is still switched to; the dashboard then asks for the
/// password, and the next `remember` keeps the new session.
@objc(AccountsPlugin)
public class AccountsPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "AccountsPlugin"
    public let jsName = "MiCyteAccounts"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "remember", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "list", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "switchTo", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "add", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "forget", returnType: CAPPluginReturnPromise),
    ]

    /// The hosts a sign-in's cookies live on: `server.allowNavigation` in
    /// capacitor.config.json, which `ci/check_app_contract.py` holds this list to.
    static let sessionHosts = ["micyte.com", "auth.fruitfulnetworkdevelopment.com"]

    @objc func remember(_ call: CAPPluginCall) {
        guard let account = Self.key(call.getString("account")) else {
            call.reject("an account to remember is required")
            return
        }
        let label = call.getString("label") ?? account
        DispatchQueue.main.async {
            self.keep(account, label: label) { kept in
                kept ? call.resolve(["account": account]) : call.reject("this phone could not keep the account")
            }
        }
    }

    @objc func list(_ call: CAPPluginCall) {
        let rows = AccountVault.accounts().compactMap { account -> [String: Any]? in
            guard let record = AccountVault.read(account) else { return nil }
            var row: [String: Any] = ["account": account, "label": record.label]
            if let saved = record.saved {
                row["saved"] = ISO8601DateFormatter().string(from: saved)
            }
            return row
        }
        let sorted = rows.sorted {
            ($0["label"] as? String ?? "").localizedCaseInsensitiveCompare($1["label"] as? String ?? "")
                == .orderedAscending
        }
        call.resolve(["accounts": sorted])
    }

    @objc func switchTo(_ call: CAPPluginCall) {
        guard let account = Self.key(call.getString("account")), let record = AccountVault.read(account) else {
            call.reject("that account is not kept on this phone")
            return
        }
        let from = Self.key(call.getString("from"))
        DispatchQueue.main.async {
            self.keepIfKnown(from, unless: account) {
                self.replaceSession(with: record.cookies) {
                    self.openDashboard()
                    call.resolve(["account": account])
                }
            }
        }
    }

    @objc func add(_ call: CAPPluginCall) {
        let from = Self.key(call.getString("from"))
        DispatchQueue.main.async {
            self.keepIfKnown(from, unless: nil) {
                // The session left in the web view is the one just kept; clearing it opens the
                // sign-in, where the next account signs in. Nobody is signed out on the server.
                self.replaceSession(with: []) {
                    self.openDashboard()
                    call.resolve([:])
                }
            }
        }
    }

    @objc func forget(_ call: CAPPluginCall) {
        guard let account = Self.key(call.getString("account")) else {
            call.reject("an account to forget is required")
            return
        }
        AccountVault.delete(account)
        call.resolve(["account": account])
    }

    // MARK: - the web view's session

    private static func key(_ value: String?) -> String? {
        let trimmed = (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty || trimmed.count > 256 ? nil : trimmed
    }

    private static func isSession(_ cookie: HTTPCookie) -> Bool {
        let domain = cookie.domain.hasPrefix(".") ? String(cookie.domain.dropFirst()) : cookie.domain
        return sessionHosts.contains { $0 == domain || $0.hasSuffix("." + domain) }
    }

    private var cookieStore: WKHTTPCookieStore? {
        bridge?.webView?.configuration.websiteDataStore.httpCookieStore
    }

    private func sessionCookies(_ done: @escaping ([HTTPCookie]) -> Void) {
        guard let store = cookieStore else { done([]); return }
        store.getAllCookies { cookies in done(cookies.filter(Self.isSession)) }
    }

    private func keep(_ account: String, label: String, _ done: @escaping (Bool) -> Void) {
        sessionCookies { cookies in
            done(AccountVault.write(account, KeptAccount(label: label, saved: Date(), cookies: cookies)))
        }
    }

    /// Keeps the session in the web view under `account` when that account is already kept
    /// (its label stays); an account the page never named is not created here.
    private func keepIfKnown(_ account: String?, unless other: String?, _ then: @escaping () -> Void) {
        guard let account = account, account != other, let known = AccountVault.read(account) else {
            then()
            return
        }
        keep(account, label: known.label) { _ in then() }
    }

    private func replaceSession(with cookies: [HTTPCookie], _ then: @escaping () -> Void) {
        guard let store = cookieStore else { then(); return }
        sessionCookies { current in
            let group = DispatchGroup()
            for cookie in current {
                group.enter()
                store.delete(cookie) { group.leave() }
            }
            group.notify(queue: .main) {
                let restore = DispatchGroup()
                for cookie in cookies {
                    restore.enter()
                    store.setCookie(cookie) { restore.leave() }
                }
                restore.notify(queue: .main) { then() }
            }
        }
    }

    /// The dashboard by name, not the server URL: a phone that kept no account at start opened
    /// on Browse (`MainViewController.instanceDescriptor`).
    private func openDashboard() {
        bridge?.webView?.load(URLRequest(url: MainViewController.dashboard))
    }
}

/// One kept account: what the page called it, when it was kept, and its session's cookies.
struct KeptAccount {
    let label: String
    let saved: Date?
    let cookies: [HTTPCookie]
}

/// The Keychain, one generic-password item per account, readable on this device only and
/// only once it has been unlocked since starting.
enum AccountVault {
    static let service = "com.micyte.app.accounts"

    static func accounts() -> [String] {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecMatchLimit as String: kSecMatchLimitAll,
            kSecReturnAttributes as String: true,
        ]
        var found: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &found) == errSecSuccess,
              let items = found as? [[String: Any]] else { return [] }
        return items.compactMap { $0[kSecAttrAccount as String] as? String }
    }

    static func read(_ account: String) -> KeptAccount? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnData as String: true,
        ]
        var found: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &found) == errSecSuccess,
              let data = found as? Data,
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil),
              let body = plist as? [String: Any] else { return nil }
        let cookies = (body["cookies"] as? [[String: Any]] ?? []).compactMap { properties -> HTTPCookie? in
            var keyed: [HTTPCookiePropertyKey: Any] = [:]
            for (name, value) in properties { keyed[HTTPCookiePropertyKey(name)] = value }
            return HTTPCookie(properties: keyed)
        }
        return KeptAccount(label: body["label"] as? String ?? account, saved: body["saved"] as? Date, cookies: cookies)
    }

    @discardableResult
    static func write(_ account: String, _ record: KeptAccount) -> Bool {
        var body: [String: Any] = ["label": record.label, "cookies": record.cookies.map(plist)]
        if let saved = record.saved { body["saved"] = saved }
        guard let data = try? PropertyListSerialization.data(fromPropertyList: body, format: .binary, options: 0)
        else { return false }
        delete(account)
        let item: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            kSecValueData as String: data,
        ]
        return SecItemAdd(item as CFDictionary, nil) == errSecSuccess
    }

    static func delete(_ account: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
    }

    /// A cookie as a property list: its properties, with a URL written as text.
    private static func plist(_ cookie: HTTPCookie) -> [String: Any] {
        var out: [String: Any] = [:]
        for (key, value) in cookie.properties ?? [:] {
            switch value {
            case let text as String: out[key.rawValue] = text
            case let date as Date: out[key.rawValue] = date
            case let number as NSNumber: out[key.rawValue] = number
            case let url as URL: out[key.rawValue] = url.absoluteString
            default: continue
            }
        }
        return out
    }
}
