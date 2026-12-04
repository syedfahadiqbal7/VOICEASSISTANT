allprojects {
    repositories {
        google()
        mavenCentral()
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)
}
subprojects {
    project.evaluationDependsOn(":app")
}

// Flutter plugin modules (including flutter_appauth) declare compileSdk in their
// own build scripts. Apply the API 35 override after every subproject has been
// evaluated, but before Android variant/task configuration is finalized.
gradle.projectsEvaluated {
    subprojects.forEach { subproject ->
        if (subproject.plugins.hasPlugin("com.android.library")) {
            subproject.extensions.configure<com.android.build.api.dsl.LibraryExtension> {
                compileSdk = 35
            }
        }
    }
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
