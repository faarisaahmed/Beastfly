[assembly: System.Reflection.AssemblyVersion("1.0.0.0")]
// A mod that uses the Modding API, so it can only be for Hollow Knight.
namespace ApiMod { public class Mod { public string Use() { return Modding.ModHooks.ModVersion; } } }
