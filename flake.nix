# Nix packaging for the Linux fork: Blood (the compiler Sap is written in) and git-sap.
#
#   nix build            git-sap, with the Blood unit tests run in the build
#   nix run .#blood --   the pinned Blood toolchain, for development (blood check, blood test, ...)
#   nix develop          a shell with that Blood on PATH
#
# Blood's release binary keys its bundled standard library (std-store/) by a digest of its own executable image.
# The package patches the binary for Nix (no nix-ld needed, in the build sandbox or anywhere) and then rebuilds the
# std-store from the same release's source with the patched binary, so the two match again.
{
  description = "git sap: copy-on-write Git worktrees for Linux (an untested personal fork of rtzll/sap)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      systems = [ "x86_64-linux" ];
      forAll = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      # Keep in step with package.blood's toolchain and package.lock.
      bloodVersion = "0.0.25";
      bloodHash = "sha256-DF6Qh37aKhdFANvgLzezWwxedxp+YJGbPrQstRf9foQ=";
      # The release's tag commit (v0.0.25), whose std/ the std-store is rebuilt from.
      bloodRev = "427981f4d5a53da52eaa1f70b75170bd23c2de46";
      bloodSrcHash = "sha256-2u4qny62ikTgKrgdQzO0ZXVj7nXwHL4GJCtEB6c1bFE=";
      lock = {
        commit = "427981f4d5a53da52eaa1f70b75170bd23c2de46";
        blake3 = "aba798d9b2015ce8b0b00bd7c4b261c4eb4dce4e5ebe5681493b44d6226e4b0a";
        # blood.digest("blood.pkg.ws-member.v2", url, commit, "verify"): the workspace-sibling receipt's name.
        wsReceipt = "0478874960a188d4c18dfd3f301f72afb0a07737c80748628f1a575f47eea8c1";
        # The Git provenance receipts `blood pkg fetch` writes for this lock entry: by ref (.tag-) and by commit
        # (.git-). Each is named by a digest of (url, ref or commit) and holds that digest.
        tagReceipt = "d08081635eaa9e800df76e4e123f2554cd7fba869c90592e55aeb1e3b10fa555";
        gitReceipt = "df732bdc73568c65c83011d9fffcb3f288c4c04d3be631916d456a9d2367281e";
        hash = "sha256-Pr7TynkTZY+m/bdPGFwN8P7L6wr0ueW446gxv1EDLUQ=";
      };
    in
    {
      packages = forAll (
        pkgs:
        let
          # The release compiler, made to run anywhere: patchelf gives it Nix's loader, which changes the
          # executable image that Blood keys its bundled standard library (std-store/) by, so the std-store
          # is then rebuilt from the same release's source with this very binary (`blood build --std-store`).
          # Nothing touches the binary after that: no strip, no further patching.
          bloodSrc = pkgs.fetchFromGitHub {
            owner = "anomalyco";
            repo = "blood";
            rev = bloodRev;
            hash = bloodSrcHash;
          };
          blood = pkgs.stdenv.mkDerivation {
            pname = "blood";
            version = bloodVersion;
            src = pkgs.fetchurl {
              url = "https://github.com/anomalyco/blood/releases/download/v${bloodVersion}/blood-${bloodVersion}-linux-x86_64.tar.gz";
              hash = bloodHash;
            };
            sourceRoot = ".";
            nativeBuildInputs = [
              pkgs.autoPatchelfHook
              pkgs.makeWrapper
              pkgs.llvmPackages.clang
              pkgs.llvmPackages.bintools
              pkgs.git
            ];
            buildInputs = [ pkgs.stdenv.cc.cc.lib ];
            dontConfigure = true;
            dontBuild = true;
            dontFixup = true;
            installPhase = ''
              runHook preInstall
              mkdir -p $out/libexec/blood $out/bin
              cp -r . $out/libexec/blood
              autoPatchelf $out/libexec/blood/blood $out/libexec/blood/blood-dev
              export HOME=$TMPDIR/home XDG_CACHE_HOME=$TMPDIR/cache
              mkdir -p $HOME
              cp -r ${bloodSrc} $TMPDIR/blood-src
              chmod -R u+w $TMPDIR/blood-src
              # BLOOD_CC: Blood resolves a `clang` found on PATH to the compiler behind it, which skips Nix's
              # wrapper and with it libc and the C runtime. Name the wrapper itself.
              export BLOOD_CC=${pkgs.llvmPackages.clang}/bin/clang
              (cd $TMPDIR/blood-src && $out/libexec/blood/blood build --std-store $TMPDIR/sealed-std)
              rm -rf $out/libexec/blood/std-store
              mv $TMPDIR/sealed-std $out/libexec/blood/std-store
              # Blood links with Clang and ld.lld (GNU ld fails on a TLS mismatch), Nix's wrapped one (bintools), which knows
              # where libc is. They go at the end of PATH,
              # so a toolchain already on PATH (or BLOOD_CC) still wins.
              for exe in blood blood-dev; do
                makeWrapper $out/libexec/blood/$exe $out/bin/$exe \
                  --set-default BLOOD_CC ${pkgs.llvmPackages.clang}/bin/clang \
                  --suffix PATH : ${
                    lib.makeBinPath [
                      pkgs.llvmPackages.clang
                      pkgs.llvmPackages.bintools
                    ]
                  }
              done
              runHook postInstall
            '';
            meta = {
              description = "Blood language compiler, test runner and language server";
              homepage = "https://github.com/anomalyco/blood";
              license = lib.licenses.mit;
              sourceProvenance = [
                lib.sourceTypes.binaryNativeCode
                lib.sourceTypes.fromSource
              ];
              mainProgram = "blood";
            };
          };
          # package.lock's test dependency, placed where `blood pkg fetch` would put it. Blood checks its hash.
          verify = pkgs.fetchFromGitHub {
            owner = "anomalyco";
            repo = "blood";
            rev = lock.commit;
            hash = lock.hash;
            sparseCheckout = [ "pkg/verify" ];
          };
          git-sap = pkgs.stdenv.mkDerivation {
            pname = "git-sap";
            version = "0.1.0";
            src = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [
                ./package.blood
                ./package.lock
                ./src
              ];
            };
            nativeBuildInputs = [
              blood
              pkgs.git
            ];
            dontConfigure = true;
            buildPhase = ''
              runHook preBuild
              export HOME=$TMPDIR/home XDG_CACHE_HOME=$TMPDIR/cache
              # Blood's package cache as `blood pkg fetch` leaves it: the package under its BLAKE3, plus the receipt
              # naming it pkg/verify of the blood repository at the locked commit (keyed on url, commit and name), and its
              # provenance receipts.
              pkgs=$XDG_CACHE_HOME/blood/v1/pkgs
              mkdir -p $HOME $pkgs
              cp -r ${verify}/pkg/verify $pkgs/${lock.blake3}
              chmod -R u+w $pkgs
              printf '%s\npkg/verify\n' ${lock.wsReceipt} > $pkgs/.ws-${lock.wsReceipt}
              printf %s ${lock.tagReceipt} > $pkgs/.tag-${lock.tagReceipt}
              printf %s ${lock.gitReceipt} > $pkgs/.git-${lock.gitReceipt}
              blood build --release -o git-sap
              runHook postBuild
            '';
            doCheck = true;
            # Unit tests; the integration suite in tools/ is checks.integration.
            checkPhase = ''
              runHook preCheck
              blood test
              runHook postCheck
            '';
            installPhase = ''
              runHook preInstall
              install -Dm755 git-sap $out/bin/git-sap
              runHook postInstall
            '';
            meta = {
              description = "Copy-on-write Git worktrees for Linux (btrfs, XFS and other reflink filesystems)";
              homepage = "https://github.com/rtzll/sap";
              license = lib.licenses.mit;
              platforms = systems;
              mainProgram = "git-sap";
            };
          };
        in
        {
          inherit blood git-sap;
          default = git-sap;
        }
      );
      # The integration suite (tools/) against the built git-sap. It needs a reflink filesystem for the build
      # directory (btrfs or XFS /tmp). Two tests run outside the sandbox only: two btrfs subvolumes (tag `subvolume`)
      # and extended attributes, which the sandbox refuses (tag `xattr`). Run everything with
      # `nix develop -c sh -c 'blood build --release -o git-sap && cd tools && blood test'`.
      checks = forAll (
        pkgs:
        let
          inherit (self.packages.${pkgs.stdenv.hostPlatform.system}) blood git-sap;
        in
        {
          inherit git-sap;
          integration = pkgs.stdenv.mkDerivation {
            name = "git-sap-integration";
            src = lib.fileset.toSource {
              root = ./.;
              fileset = ./tools;
            };
            nativeBuildInputs = [
              blood
              pkgs.git
              pkgs.attr
            ];
            dontConfigure = true;
            dontInstall = true;
            buildPhase = ''
              runHook preBuild
              export HOME=$TMPDIR/home XDG_CACHE_HOME=$TMPDIR/cache
              mkdir -p $HOME
              install -m755 ${lib.getExe git-sap} git-sap
              (cd tools && blood test --skip-tag subvolume --skip-tag xattr)
              touch $out
              runHook postBuild
            '';
          };
        }
      );
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [
            self.packages.${pkgs.stdenv.hostPlatform.system}.blood
            pkgs.git
            pkgs.attr
          ];
        };
      });
      formatter = forAll (pkgs: pkgs.nixfmt-rfc-style);
    };
}
