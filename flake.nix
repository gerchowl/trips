{
  description = "trips — generic holiday-rental booking workflow (skill, schemas, templates, platform notes)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    let
      # Consumed by instance repos: `shellHook = trips.lib.shellHook;`
      # Links the skill and this repo's files into the instance checkout.
      shellHook = ''
        export TRIPS_HOME=${self}
        mkdir -p .claude/skills
        ln -sfn ${self}/skills/trips .claude/skills/trips
        ln -sfn ${self} .trips
      '';
    in
    {
      lib = { inherit shellHook; };
    }
    // flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        python = pkgs.python3.withPackages (ps: with ps; [ polars pyyaml rapidfuzz ]);
        tools = with pkgs; [ python jq yq-go ripgrep curl ];
      in
      {
        # Toolset an instance shell should include.
        packages.tools = pkgs.buildEnv { name = "trips-tools"; paths = tools; };

        devShells.default = pkgs.mkShell {
          name = "trips";
          packages = tools;
          shellHook = ''
            git config core.hooksPath .githooks
          '';
        };
      });
}
