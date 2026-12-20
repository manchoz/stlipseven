cask "stlipseven" do
  version "0.3.0"
  sha256 "ab26a2094fbbe7d6aaee69d0c27f5eafc97f8f26c2f018444d93a0a959617128"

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
