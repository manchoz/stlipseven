cask "stlipseven" do
  version "0.3.0"
  sha256 "REPLACE_WITH_ARM64_SHA256"

  url "https://github.com/manchoz/stlipseven/releases/download/v#{version}/StlipSeven-#{version}-macos-arm64.dmg"
  name "StlipSeven Field"
  desc "Field-recorder multitrack archive manager and stereo stem extractor"
  homepage "https://github.com/manchoz/stlipseven"

  depends_on macos: ">= :monterey"
  depends_on arch: :arm64

  app "StlipSeven.app"
  binary "#{appdir}/StlipSeven.app/Contents/MacOS/stlipseven-cli", target: "stlipseven"

  zap trash: [
    "~/Library/Application Support/StlipSeven",
    "~/Library/Preferences/com.stlipseven.field.plist",
  ]
end
