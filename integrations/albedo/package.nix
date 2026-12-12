# Use Albedo's extension ABI and exact SDK, compiler and OTP, not a second daemon tree.
{ albedo, system, configPath, cli, defaultMemory ? true }:
let
  pkgs = albedo.inputs.nixpkgs.legacyPackages.${system};
  inherit (pkgs) lib;
  packages = albedo.packages.${system};
  python = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ./native.py
      ./recall.py
      (lib.fileset.fileFilter (f: f.hasExt "py" && !(lib.hasPrefix "test_" f.name))
        ../codex)
    ];
  };
  bridge = pkgs.writeShellScript "mneme-albedo" ''
    # Also isolate the passive core collector's child interpreter.
    unset PYTHONPATH PYTHONHOME
    export PYTHONNOUSERSITE=1
    exec ${pkgs.python3}/bin/python3 -I -B ${python}/albedo/native.py \
      --config ${lib.escapeShellArg configPath} --cli ${lib.escapeShellArg cli} "$@"
  '';
  extension = pkgs.stdenv.mkDerivation {
    pname = "albedo-ext-mneme";
    inherit (builtins.fromTOML (builtins.readFile ./gleam.toml)) version;
    src = lib.fileset.toSource {
      root = ./.;
      fileset = lib.fileset.unions [ ./gleam.toml ./src ];
    };
    nativeBuildInputs = [ pkgs.gleam pkgs.beam.packages.erlang_29.erlang ];
    buildPhase = ''
      runHook preBuild
      gleam format --check src
      substituteInPlace src/mneme.gleam --replace-fail '@mnemeBridge@' '${bridge}'
      mkdir lib
      for app in ${packages.workspace-hex}/*/; do ln -s "$app" lib/; done
      ${lib.concatMapStringsSep "\n" (name: "ln -s ${packages.${name}.library} lib/${name}")
        [ "albedo_bytes" "albedo_model" "albedo_ports" "albedo_sdk" ]}
      gleam compile-package --no-dev --target erlang --package . --lib lib --out compiled
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      mkdir -p "$out/lib/mneme"
      cp -r compiled/ebin "$out/lib/mneme/"
      runHook postInstall
    '';
    passthru = { albedoExtension = "mneme"; inherit bridge; };
  };
in
packages.albedo.override (old: {
  extensions = old.extensions ++ [ extension ];
  # The registry's default IDs are sealed at build time. Keep Markdown memory
  # installed (including its file transfer adapter), but not on by default.
  baseDaemon = if !defaultMemory then old.baseDaemon else old.baseDaemon.overrideAttrs (prev: {
    postPatch = (prev.postPatch or "") + ''
      substituteInPlace src/albedo/composition/extensions.gleam \
        --replace-fail '"memory"' '"mneme"'
    '';
  });
})
