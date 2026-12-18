fn main() {
    println!("cargo:rerun-if-changed=src/stretch.cpp");
    println!("cargo:rerun-if-changed=vendor/signalsmith");
    let mut cpp = cc::Build::new();
    cpp.cpp(true)
        .std("c++17")
        .include("vendor/signalsmith")
        .file("src/stretch.cpp");
    // Reassociation/FMA changes phase decisions between the continuous
    // and paged builds, even with the same FFT parameters.
    if cpp.get_compiler().is_like_msvc() {
        cpp.flag("/EHsc").flag("/fp:precise");
    } else {
        cpp.flag("-ffp-contract=off");
    }
    cpp.compile("countin_stretch");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        println!("cargo:rustc-link-arg=-Wl,-undefined,dynamic_lookup");
    }
}
