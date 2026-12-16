[assembly: System.Reflection.AssemblyVersion("1.0.0.0")]
// A BepInEx plugin for Silksong.
namespace LoaderMod { public class Plugin : BepInEx.BaseUnityPlugin { public int Use() { return HeroController.Silk; } } }
