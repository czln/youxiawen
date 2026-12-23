import AppKit
import InputMethodKit

extension SquirrelInputController {
  func addAIPresetItems(to menu: NSMenu) {
    let client = NSApp.squirrelAppDelegate.aiClient
    let selected = client.preset
    for (index, preset) in AICompletionClient.presets.enumerated() {
      let item = menu.addItem(withTitle: preset.title, action: #selector(selectAIPreset(_:)), keyEquivalent: "")
      item.target = self
      item.tag = index
      item.state = selected == preset.id ? .on : .off
      item.isEnabled = client.isEnabled
    }
  }

  @objc func selectAIPreset(_ sender: Any?) {
    // InputMethodKit sends a command dictionary. AppKit can also send the item directly.
    let item = (sender as? NSDictionary)?[kIMKCommandMenuItemName] as? NSMenuItem ?? sender as? NSMenuItem
    let presets = AICompletionClient.presets
    guard let item, item.isEnabled, presets.indices.contains(item.tag) else { return }
    let client = NSApp.squirrelAppDelegate.aiClient
    guard client.isEnabled else { return }
    client.preset = presets[item.tag].id
  }
}
