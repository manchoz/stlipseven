cask "stlipseven" do
  arch arm: "arm64", intel: "x86_64"

  version "0.2.1"
  sha256 arm:   "REPLACE_WITH_ARM64_SHA256",
         intel: "REPLACE_WITH_X86_64_SHA256"

  url "https://github.com/manchoz/stlipseven/releases/download/v#{version}/StlipSeven-#{version}-macos-#{arch}.dmg"
  name "StlipSeven Field"
  desc "Field-recorder multitrack archive manager and stereo stem extractor"
  homepage "https://github.com/manchoz/stlipseven"

  depends_on macos: ">= :monterey"

  app "StlipSeven.app"
  binary "#{appdir}/StlipSeven.app/Contents/MacOS/stlipseven-cli", target: "stlipseven"

  zap trash: [
    "~/Library/Application Support/StlipSeven",
    "~/Library/Preferences/com.stlipseven.field.plist",
  ]
end
