import UIKit
import Capacitor

/// The app's one screen: Capacitor's web view on micyte.com, plus what a phone expects of it
/// that a browser tab does not do by itself: pull down to reload, swipe from the edge to go
/// back, a screen that does not zoom, and more than one account.
class MainViewController: CAPBridgeViewController {
    /// A signed-in account's pages (`server.url` in capacitor.config.json).
    static let dashboard = URL(string: "https://micyte.com/dashboard/")!
    /// The network signed out: micyte.com's Browse, the app's Network page without an
    /// account, whose menu signs in.
    static let browse = URL(string: "https://micyte.com/network")!

    private let refresh = UIRefreshControl()

    /// Where the app opens (the operator, 2026-12-01: the app is used without signing in).
    /// A phone that keeps no account opens on Browse; once the dashboard has kept one (it
    /// keeps each session it is shown, `AccountsPlugin.remember`), the app opens on the
    /// dashboard, as before. Read once, at start: a sign-in from Browse goes to the dashboard
    /// by its own link.
    override func instanceDescriptor() -> InstanceDescriptor {
        let descriptor = super.instanceDescriptor()
        if AccountVault.accounts().isEmpty {
            descriptor.serverURL = MainViewController.browse.absoluteString
        }
        return descriptor
    }

    override func capacitorDidLoad() {
        super.capacitorDidLoad()
        // The accounts on this phone (`AccountsPlugin`), registered before the first page
        // loads so the page can ask for them by name.
        bridge?.registerPluginInstance(AccountsPlugin())
        guard let webView = webView else { return }
        webView.allowsBackForwardNavigationGestures = true
        // The screen does not zoom (the operator, 2026-11-30): a pinch belongs to the surface
        // under it, a map or the domain graph, which zooms within itself. The dashboard's page
        // also fixes its scale for the app; this covers the sign-in pages, which do not.
        webView.scrollView.pinchGestureRecognizer?.isEnabled = false
        // Capacitor turns the bounce off, and a refresh control cannot be pulled without it.
        webView.scrollView.bounces = true
        refresh.addTarget(self, action: #selector(reload), for: .valueChanged)
        webView.scrollView.refreshControl = refresh
    }

    @objc private func reload() {
        webView?.reload()
        refresh.endRefreshing()
    }
}
