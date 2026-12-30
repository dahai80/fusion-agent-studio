# Fusion-MLX Agent Studio — local agent development platform for Apple Silicon.
# Generated from PyPI 0.19.32 dependency resolution by gen_formula.py;
# regenerate on version bumps (see packaging/homebrew/README.md).
class FusionAgentStudio < Formula
  include Language::Python::Virtualenv

  desc "Local-first AI agent orchestration platform (daemon RPC + REST + CLI)"
  homepage "https://github.com/dahai80/fusion-agent-studio"
  url "https://files.pythonhosted.org/packages/78/64/c646e1265440ccfc2c72e2a5adcbcb944a6b92d6d7bb7a1c1256e546de17/fusion_agent_studio-0.19.32.tar.gz"
  sha256 "4cedc141ec975276d7a7d4b32e690a1da39c89ec8b98d10950541e451883488f"
  license "Apache-2.0"

  depends_on "python@3.12"

  resource "agent-client-protocol" do
    url "https://files.pythonhosted.org/packages/21/61/0a2186c8ca53cf464767d4c4fb7fd9e23f48ce4547c2fa0d1c83a4d52410/agent_client_protocol-0.12.1-py3-none-any.whl"
    sha256 "aaf3cc301ed87d9e2c4ccb91adfe1cd58784355f6ce7e513f50e7ca2391862ef"
  end
  resource "aiofiles" do
    url "https://files.pythonhosted.org/packages/bc/8a/340a1555ae33d7354dbca4faa54948d76d89a27ceef032c8c3bc661d003e/aiofiles-25.1.0-py3-none-any.whl"
    sha256 "abe311e527c862958650f9438e859c1fa7568a141b22abcd015e120e86a85695"
  end
  resource "aiohappyeyeballs" do
    url "https://files.pythonhosted.org/packages/71/43/1947f06babed6b3f1d7f38b0c767f52df66bfb2bc10b468c4a7de9eceff2/aiohappyeyeballs-2.7.1-py3-none-any.whl"
    sha256 "9243213661e29250eb41368e5daa826fc017156c3b8a11440826b2e3ed376472"
  end
  resource "aiohttp" do
    url "https://files.pythonhosted.org/packages/68/30/173960c42b05a6c59f7558e4b12a4b0d9ba376cf6aa9bde7f9e08a30ca8d/aiohttp-3.14.5-py3-none-any.whl"
    sha256 "efc21a454892828368b11c2c780de0ff8bc991f73f6b99c6b66e56205470929b"
  end
  resource "aiosignal" do
    url "https://files.pythonhosted.org/packages/fb/76/641ae371508676492379f16e2fa48f4e2c11741bd63c48be4b12a6b09cba/aiosignal-1.4.0-py3-none-any.whl"
    sha256 "053243f8b92b990551949e63930a839ff0cf0b0ebbe0597b0f3fb19e1a0fe82e"
  end
  resource "annotated-doc" do
    url "https://files.pythonhosted.org/packages/5e/b1/9530d6bee606979d54501adcc767d958a38929827f11a524b0d93429d2ad/annotated_doc-0.0.7-py3-none-any.whl"
    sha256 "6bc31bbbec6dfaaedc1676dbc11dbda96fe22a2b5c400e9ebad113fec44a9dc6"
  end
  resource "annotated-types" do
    url "https://files.pythonhosted.org/packages/55/0d/2169574afa94e34f477ceba1e739ae508ddc920b8a54c9e8fa6427054fda/annotated_types-0.9.0-py3-none-any.whl"
    sha256 "aaec44242fa1ca64010f6ee8b9f5c19108ad9d0ffed1bdf51a6676c639261ed0"
  end
  resource "anyio" do
    url "https://files.pythonhosted.org/packages/7f/91/e3093099b1b5fc519da2d0a3c08068408f0e9693481ae7bce5ccfd444280/anyio-4.17.0-py3-none-any.whl"
    sha256 "211f4001d0faeb9c51acbb0555f063aa074a1b19f93ae577af258c1a4b6db765"
  end
  resource "attrs" do
    url "https://files.pythonhosted.org/packages/64/b4/17d4b0b2a2dc85a6df63d1157e028ed19f90d4cd97c36717afef2bc2f395/attrs-26.1.0-py3-none-any.whl"
    sha256 "c647aa4a12dfbad9333ca4e71fe62ddc36f4e63b2d260a37a8b83d2f043ac309"
  end
  resource "certifi" do
    url "https://files.pythonhosted.org/packages/6d/39/5eec3296860b94ac20bb8ed807725b88f6adfab3f343df592afd975f5f86/certifi-2026.11.20-py3-none-any.whl"
    sha256 "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f"
  end
  resource "click" do
    url "https://files.pythonhosted.org/packages/31/7d/164b7ffc8624fe9efb4221bf9af485d5c1e41b9ae118045d2b6dc5457d8b/click-8.5.1-py3-none-any.whl"
    sha256 "8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37"
  end
  resource "fastapi" do
    url "https://files.pythonhosted.org/packages/5d/7b/53e361edeed77887a3b663599aada4aaad51d0243483f444a007e617c728/fastapi-0.170.4-py3-none-any.whl"
    sha256 "6d5cb79937df7b60aebc79b1907a8f17e7785dbd1f54e5607db0ba10238b6a9f"
  end
  resource "frozenlist" do
    url "https://files.pythonhosted.org/packages/9a/9a/e35b4a917281c0b8419d4207f4334c8e8c5dbf4f3f5f9ada73958d937dcc/frozenlist-1.8.0-py3-none-any.whl"
    sha256 "0c18a16eab41e82c295618a77502e17b195883241c563b00f0aa5106fc4eaa0d"
  end
  resource "fusion-contracts" do
    url "https://files.pythonhosted.org/packages/ea/c8/9b6a529bf7488f582784d36ed06dd281772ae408786fd7ca58da05c2234e/fusion_contracts-0.1.1-py3-none-any.whl"
    sha256 "80245bfc33dc96c3264a821ed2082fb179672cf640b117a60f68ee67d7441c06"
  end
  resource "fusion-core" do
    url "https://files.pythonhosted.org/packages/e9/6e/53e7225d583efabc317c0099407b9cf88698f0a0779a9124286fdde359f9/fusion_core-0.19.0-py3-none-any.whl"
    sha256 "91ebb0e502668116f92dcc8894ca8962318aa7167eef1b16ff67912170606164"
  end
  resource "fusion-harness" do
    url "https://files.pythonhosted.org/packages/47/63/fdcd6988d7ad6204bf65a68af4de39b3713908c4e60f14d6df89d54fde93/fusion_harness-0.76.0-py3-none-any.whl"
    sha256 "b873e03988f7f8d808d67c0da2f5ecfc4221fca29bb8a62dce20638f5c9bdee9"
  end
  resource "h11" do
    url "https://files.pythonhosted.org/packages/04/4b/29cac41a4d98d144bf5f6d33995617b185d14b22401f75ca86f384e87ff1/h11-0.16.0-py3-none-any.whl"
    sha256 "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86"
  end
  resource "httpcore" do
    url "https://files.pythonhosted.org/packages/7e/f5/f66802a942d491edb555dd61e3a9961140fd64c90bce1eafd741609d334d/httpcore-1.0.9-py3-none-any.whl"
    sha256 "2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55"
  end
  resource "httpx" do
    url "https://files.pythonhosted.org/packages/82/c6/dddba524648da23345e446e6413530474e19e44122dba752d34ae7c4ae57/httpx-0.29.0-py3-none-any.whl"
    sha256 "6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1"
  end
  resource "idna" do
    url "https://files.pythonhosted.org/packages/30/a7/caf58945e4b58d65a2e1600a58874c054186ed409c4ea39de423a0862dcb/idna-3.22-py3-none-any.whl"
    sha256 "31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4"
  end
  resource "json_repair" do
    url "https://files.pythonhosted.org/packages/34/5d/830e339fde8424954c79a5aaa9963b4f07096bfc5869c028967a05befd54/json_repair-0.64.11-py3-none-any.whl"
    sha256 "54072db1ce8b6fbeba2035dec2b359870a5f14992ad372f43af44f21c4c40b56"
  end
  resource "multidict" do
    url "https://files.pythonhosted.org/packages/ec/38/b3f8b95b76e9d02532d6fffce4ff475ab2e0968b9d25fbcb1041424f5fac/multidict-7.3.0-py3-none-any.whl"
    sha256 "d1d864bdcc5bc0e1cbd1d0c2a4ade7ce7e5474955440a60fb1fd6d0196657fdb"
  end
  resource "opentelemetry-api" do
    url "https://files.pythonhosted.org/packages/df/7a/5fb1f2575720f2eede57a24fa0b30a44b12e38d3ca1ca1268a4df2b6475b/opentelemetry_api-1.46.2-py3-none-any.whl"
    sha256 "fabde235081afc2c5a5203d5df75e15297720295c423a6258ac729b60d6ac15e"
  end
  resource "propcache" do
    url "https://files.pythonhosted.org/packages/f5/cd/785c64ed382f3f04201870267b02783f63b4678c2acfddc177a3ebcc2727/propcache-0.5.4-py3-none-any.whl"
    sha256 "62c60aec739ed00124573cce1178138fd690c7676352d67a37328c1cf51d7468"
  end
  resource "pydantic" do
    url "https://files.pythonhosted.org/packages/8a/8c/824a686c4ba815ddb0722f9e66272088bccd4e1ae1d2f7015375e4a4fc7f/pydantic-2.14.4-py3-none-any.whl"
    sha256 "653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc"
  end
  resource "setproctitle" do
    url "https://files.pythonhosted.org/packages/b1/36/e7a4b93d7457ed12a1a2b49b042c25848a8847b15f7808159f2ccce91fdd/setproctitle-1.3.8-cp312-cp312-macosx_10_13_universal2.whl"
    sha256 "f9a49d8103df362272c625641a4f7b104ae584db21d0f1eec3b7a5d0d7750ed8"
  end
  resource "starlette" do
    url "https://files.pythonhosted.org/packages/4f/c5/fe416a5a1e7666ad242bfe3fc875a3e0bc41636d0dbe55392ea6cabdda36/starlette-1.11.2-py3-none-any.whl"
    sha256 "90b90d0111f9dee1411d613b4a57efb31e6cd8c3f506efddd5f7b15dd32e1aa1"
  end
  resource "typing_extensions" do
    url "https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl"
    sha256 "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8"
  end
  resource "typing-inspection" do
    url "https://files.pythonhosted.org/packages/de/0c/ea2544850a7c135e15033a5c7a8e7211136184b7ae63e2239d557c2b3019/typing_inspection-0.4.5-py3-none-any.whl"
    sha256 "bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39"
  end
  resource "uvicorn" do
    url "https://files.pythonhosted.org/packages/0c/91/6f86d2781c752382f77f9b7f1dbbbaafd5172e9cc7b36a9804f99a0d9007/uvicorn-0.58.0-py3-none-any.whl"
    sha256 "438461e63406d4d7688c70cfe5b83ac9bbb3dae0554e653fe4d154c64665603e"
  end
  resource "yarl" do
    url "https://files.pythonhosted.org/packages/54/22/318c7980066769c6bcd9221ed2248294f5698811da099013098c670565ed/yarl-1.25.1-py3-none-any.whl"
    sha256 "681c758b0490f9e96b78e5fa8e8dc6e648e9185bb6eaebe73183c33ea0c445f3"
  end
  on_macos do
    on_arm do
      resource "psutil" do
        url "https://files.pythonhosted.org/packages/80/c4/f5af4c1ca8c1eeb2e92ccca14ce8effdeec651d5ab6053c589b074eda6e1/psutil-7.2.2-cp36-abi3-macosx_11_0_arm64.whl"
        sha256 "1a7b04c10f32cc88ab39cbf606e117fd74721c831c98a27dc04578deb0c16979"
      end
      resource "pydantic_core" do
        url "https://files.pythonhosted.org/packages/9f/6f/4e172894c2a4ca3bacd6c5f823ea5576df25eafe7593ffeb3576895b92aa/pydantic_core-2.50.5-cp312-cp312-macosx_11_0_arm64.whl"
        sha256 "a9bcf23628860d5a90cacdc188ee3b7d0547a38eb985214f03e7002a6ca0e558"
      end
      resource "pyyaml" do
        url "https://files.pythonhosted.org/packages/b1/7a/7f92e1d4288a0b20e2657a2438b3d1df8a07bc3c65dc16eed469a0e7bf7e/pyyaml-6.0.5-cp312-cp312-macosx_11_0_arm64.whl"
        sha256 "33484b3c959ab405a3b120f664b0d8eb6aeae302b4e3fe3eab0e558d9eac7b5c"
      end
    end
    on_intel do
      resource "psutil" do
        url "https://files.pythonhosted.org/packages/e7/36/5ee6e05c9bd427237b11b3937ad82bb8ad2752d72c6969314590dd0c2f6e/psutil-7.2.2-cp36-abi3-macosx_10_9_x86_64.whl"
        sha256 "ed0cace939114f62738d808fdcecd4c869222507e266e574799e9c0faa17d486"
      end
      resource "pydantic_core" do
        url "https://files.pythonhosted.org/packages/2e/ce/c79f87db419571137da902afa5cb16f7a981943bb9e0a520886fc4ed06e6/pydantic_core-2.50.5-cp312-cp312-macosx_10_12_x86_64.whl"
        sha256 "24d23de96195ff9637e5940a7fbde3bea6a355b26fb5f491737dd803aa5d5a93"
      end
      resource "pyyaml" do
        url "https://files.pythonhosted.org/packages/ce/95/99ed2e118f4082357a8d1fba4f305a03f39311a7983241a318aa6043f7dc/pyyaml-6.0.5-cp312-cp312-macosx_10_15_x86_64.whl"
        sha256 "0fffddba0026fe4ef2b98b7a6f0066e70b83dff1cf0fb51749d779c139cf6872"
      end
    end
  end

  # virtualenv_install_with_resources only auto-detects *-py3-none-any.whl
  # resources (language/python.rb matches "[.-]py3[^-]*-none-any.whl$");
  # platform-specific wheels (cp312/abi3) would be unpacked and handed to pip
  # as a directory, which fails. Exclude them and pip-install the wheel files
  # directly (fetch still verifies sha256).
  def install
    platform_wheels = %w[setproctitle pydantic_core pyyaml psutil]
    virtualenv_install_with_resources(without: platform_wheels)
    pip = Formula["python@3.12"].opt_bin/"python3.12"
    platform_wheels.each do |name|
      res = resource(name)
      # stage triggers the download + sha256 verification; pip still gets the
      # cached wheel file itself (calling res.fetch here trips a brew bug:
      # NameError: uninitialized constant CurlDownloadStrategy::Timeout).
      res.stage do
        # pip rejects Homebrew's hash-prefixed cache filename as an invalid
        # wheel filename; copy into the stage under the clean PyPI basename.
        whl = Pathname.pwd / File.basename(res.url)
        FileUtils.cp res.cached_download, whl
        system pip, "-m", "pip", "--python=#{libexec}/bin/python",
          "install", "--no-deps", "--no-compile", "--ignore-installed", whl
      end
    end
  end

  test do
    output = shell_output("#{bin}/fusion-agent --help")
    assert_match "submit", output
  end
end
